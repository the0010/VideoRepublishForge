"""B 站合集（season）管理的离线测试。

全部用例都在默认 lane（`not network and not serial`）：这里没有任何真实网络请求，
`FakeClient` 只记录 `request_json` 收到的参数并回放预置响应。

本模块最有价值的断言是**请求形状**——上游 `bili_webup.py:796-968` 六个接口的
form/json 选择与 csrf 位置各不相同，是移植最容易出错的地方。
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from media_sink.bili import seasons as seasons_mod
from media_sink.bili.seasons import (
    DEFAULT_SECTION_TITLE,
    MAX_SEASON_PAGES,
    SEASON_EPISODE_DEL_URL,
    SEASON_EPISODES_ADD_URL,
    SEASON_SECTION_EDIT_URL,
    SEASON_SECTION_URL,
    SEASONS_LIST_URL,
    VIDEO_VIEW_URL,
    Season,
    SeasonEpisode,
    SeasonSection,
    add_to_season,
    get_season_section,
    get_video_info,
    list_all_seasons,
    list_seasons,
    remove_from_season,
    sort_season_episodes,
)
from media_sink.errors import (
    BiliUploadError,
    CookieExpiredError,
    MetaInvalidError,
    NotLoggedInError,
    RateLimitedError,
    RecoveryAction,
    ResourceNotFoundError,
    SeasonOperationFailedError,
    UploadErrorCode,
    UploadFailedError,
)


CSRF = "test-bili-jct"


class FakeClient:
    """打桩 client：只暴露 seasons.py 允许使用的三个公开扩展面之一。"""

    def __init__(self, responses: Any = None, *, csrf: str = CSRF) -> None:
        if responses is None:
            responses = []
        elif isinstance(responses, dict):
            responses = [responses]
        self._responses = list(responses)
        self._csrf = csrf
        self.calls: list[dict[str, Any]] = []

    @property
    def csrf(self) -> str:
        return self._csrf

    def request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self._responses:
            raise AssertionError("FakeClient 收到了预期之外的请求")
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "0", "data": data}


def _seasons_page(entries: list[dict[str, Any]], *, total: int | None = None) -> dict[str, Any]:
    page: dict[str, Any] = {"pn": 1, "ps": 30}
    if total is not None:
        page["total"] = total
    return _ok({"seasons": entries, "page": page})


def _season_entry(season_id: int, section_id: int) -> dict[str, Any]:
    return {
        "season": {"id": season_id, "title": f"合集{season_id}"},
        "sections": {"sections": [{"id": section_id, "title": "正片"}]},
    }


# --------------------------------------------------------------------------- #
# 请求形状：读接口
# --------------------------------------------------------------------------- #
def test_list_seasons_request_shape() -> None:
    client = FakeClient(_seasons_page([]))
    list_seasons(client, pn=2, ps=5)

    call = client.calls[0]
    assert call["method"] == "get"
    assert call["url"] == SEASONS_LIST_URL
    # 上游 :812 把 order/sort/draft 三个常量与 pn/ps 一起发出。
    assert call["params"] == {
        "pn": 2,
        "ps": 5,
        "order": "mtime",
        "sort": "desc",
        "draft": 1,
    }
    # 读接口不带 csrf。
    assert "csrf" not in call["params"]
    assert "json" not in call and "data" not in call


def test_get_season_section_omits_empty_sort() -> None:
    client = FakeClient(_ok({"episodes": []}))
    get_season_section(client, 8081933)

    call = client.calls[0]
    assert call["method"] == "get"
    assert call["url"] == SEASON_SECTION_URL
    # 上游 :838-840 只在 sort 非空时才放进 params，不发 sort=''。
    assert call["params"] == {"id": 8081933}


def test_get_season_section_passes_sort_when_given() -> None:
    client = FakeClient(_ok({"episodes": []}))
    get_season_section(client, 1, sort="desc")

    assert client.calls[0]["params"] == {"id": 1, "sort": "desc"}


def test_get_video_info_request_shape() -> None:
    client = FakeClient(_ok({"title": "T", "pages": [{"cid": 67890}]}))
    info = get_video_info(client, 12345)

    call = client.calls[0]
    assert call["method"] == "get"
    # 唯一一个不在 member.bilibili.com 上的接口（上游 :858）。
    assert call["url"] == VIDEO_VIEW_URL
    assert call["params"] == {"aid": 12345}
    assert info == {"title": "T", "pages": [{"cid": 67890}]}


# --------------------------------------------------------------------------- #
# 请求形状：写接口（csrf 位置三者各不相同）
# --------------------------------------------------------------------------- #
def test_add_to_season_sends_csrf_in_query_and_json_body() -> None:
    client = FakeClient({"code": 0, "message": "0"})
    episodes = [{"aid": 1, "cid": 2, "title": "P1", "charging_pay": 0}]
    add_to_season(client, 8081933, episodes)

    call = client.calls[0]
    assert call["method"] == "post"
    assert call["url"] == SEASON_EPISODES_ADD_URL
    # 上游 :880-886：csrf 同时出现在 query 与 json body 里。
    assert call["params"] == {"csrf": CSRF}
    assert call["json"] == {
        "sectionId": 8081933,
        "episodes": episodes,
        "csrf": CSRF,
    }
    assert call["headers"] == {"Content-Type": "application/json; charset=UTF-8"}
    assert "data" not in call


def test_add_to_season_copies_episode_mappings() -> None:
    client = FakeClient({"code": 0})
    episode = {"aid": 1, "cid": 2, "title": "P1", "charging_pay": 0}
    add_to_season(client, 1, [episode])

    sent = client.calls[0]["json"]["episodes"][0]
    assert sent == episode and sent is not episode


def test_remove_from_season_uses_form_body_without_query_csrf() -> None:
    client = FakeClient({"code": 0, "message": "0"})
    remove_from_season(client, 176218279)

    call = client.calls[0]
    assert call["method"] == "post"
    assert call["url"] == SEASON_EPISODE_DEL_URL
    # 上游 :916-919：form 编码（data=），csrf 只在 body 里，query 里没有。
    assert call["data"] == {"id": 176218279, "csrf": CSRF}
    assert "json" not in call
    assert "params" not in call


def test_sort_season_episodes_sends_csrf_only_in_query() -> None:
    client = FakeClient({"code": 0, "message": "0"})
    sorts = [{"id": 11, "sort": 1}, {"id": 22, "sort": 2}]
    sort_season_episodes(client, 8081933, 7320255, sorts)

    call = client.calls[0]
    assert call["method"] == "post"
    # 上游 :955：走的是 section/edit，不是某个专门的 sort 接口。
    assert call["url"] == SEASON_SECTION_EDIT_URL
    assert call["params"] == {"csrf": CSRF}
    # 上游 :956-962：csrf 不在 body 里；section.type 固定 1；captcha_token 固定空串。
    assert call["json"] == {
        "section": {
            "id": 8081933,
            "type": 1,
            "seasonId": 7320255,
            "title": DEFAULT_SECTION_TITLE,
        },
        "sorts": sorts,
        "captcha_token": "",
    }
    assert "csrf" not in call["json"]
    assert call["timeout"] == 15  # 上游 :963 这一个接口是 15s


def test_sort_season_episodes_custom_section_title() -> None:
    client = FakeClient({"code": 0})
    sort_season_episodes(client, 1, 2, [{"id": 3, "sort": 1}], section_title="花絮")

    assert client.calls[0]["json"]["section"]["title"] == "花絮"


# --------------------------------------------------------------------------- #
# 响应解析
# --------------------------------------------------------------------------- #
def test_list_seasons_parses_nested_shape_into_dtos() -> None:
    client = FakeClient(_seasons_page([_season_entry(7320255, 8081933)]))
    result = list_seasons(client)

    assert result == (
        Season(
            season_id=7320255,
            title="合集7320255",
            sections=(
                SeasonSection(section_id=8081933, title="正片", season_id=7320255),
            ),
        ),
    )
    # 取代上游文档的 data['seasons'][0]['sections']['sections'][0]['id']（:816）。
    assert result[0].sections[0].section_id == 8081933


def test_list_seasons_skips_rows_without_a_usable_id() -> None:
    client = FakeClient(_seasons_page([{"season": {"title": "无 id"}}, _season_entry(2, 3)]))
    result = list_seasons(client)

    assert [season.season_id for season in result] == [2]


def test_list_seasons_accepts_missing_seasons_key() -> None:
    client = FakeClient(_ok({"page": {"pn": 1, "ps": 30, "total": 0}}))
    assert list_seasons(client) == ()


def test_get_season_section_parses_episodes() -> None:
    client = FakeClient(
        _ok(
            {
                "section": {"id": 8081933, "seasonId": 7320255, "title": "正片"},
                "episodes": [
                    {"id": 176218279, "aid": 12345, "cid": 67890, "title": "第一集"},
                    {"id": "176218280", "aid": 1, "cid": 2, "title": "第二集"},
                    {"aid": 9},  # 无 episode id，跳过
                ],
            }
        )
    )
    section = get_season_section(client, 8081933)

    assert section.section_id == 8081933
    assert section.season_id == 7320255
    assert section.title == "正片"
    assert section.episodes == (
        SeasonEpisode(episode_id=176218279, aid=12345, cid=67890, title="第一集"),
        SeasonEpisode(episode_id=176218280, aid=1, cid=2, title="第二集"),
    )


def test_get_season_section_accepts_flat_layout() -> None:
    """上游只读 data['episodes']，section 元数据位置未验证，两种布局都要吃得下。"""
    client = FakeClient(_ok({"id": 42, "title": "正片", "episodes": []}))
    section = get_season_section(client, 42)

    assert section.section_id == 42
    assert section.title == "正片"
    assert section.episodes == ()


def test_get_season_section_falls_back_to_requested_id() -> None:
    client = FakeClient(_ok({"episodes": []}))
    assert get_season_section(client, 999).section_id == 999


def test_dtos_are_frozen() -> None:
    episode = SeasonEpisode(episode_id=1, aid=2, cid=3, title="x")
    with pytest.raises(FrozenInstanceError):
        episode.title = "y"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        SeasonSection(section_id=1, title="x").title = "y"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        Season(season_id=1, title="x").title = "y"  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# 错误分类：绝不允许裸 RuntimeError（上游这一族全是裸 RuntimeError）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda c: list_seasons(c), id="list_seasons"),
        pytest.param(lambda c: get_season_section(c, 1), id="get_season_section"),
        pytest.param(lambda c: get_video_info(c, 1), id="get_video_info"),
        pytest.param(lambda c: add_to_season(c, 1, [{"aid": 1}]), id="add_to_season"),
        pytest.param(lambda c: remove_from_season(c, 1), id="remove_from_season"),
        pytest.param(
            lambda c: sort_season_episodes(c, 1, 2, [{"id": 3, "sort": 1}]),
            id="sort_season_episodes",
        ),
    ],
)
def test_non_zero_code_raises_classified_error(call: Any) -> None:
    client = FakeClient({"code": -101, "message": "账号未登录"})
    with pytest.raises(BiliUploadError) as excinfo:
        call(client)

    error = excinfo.value
    assert isinstance(error, CookieExpiredError)
    # 是分类后的子类，而不是上游那种裸 RuntimeError。
    assert type(error) is not RuntimeError
    assert "code=-101" in error.detail


def test_bad_request_code_maps_to_meta_invalid() -> None:
    """上游 :939 记载缺参数会返回 -400。"""
    client = FakeClient({"code": -400, "message": "请求错误"})
    with pytest.raises(MetaInvalidError):
        sort_season_episodes(client, 1, 2, [{"id": 3, "sort": 1}])


def test_rate_limited_message_maps_to_rate_limited() -> None:
    client = FakeClient({"code": 12345, "message": "操作过于频繁，请稍后再试"})
    with pytest.raises(RateLimitedError):
        add_to_season(client, 1, [{"aid": 1}])


@pytest.mark.parametrize(
    "message",
    ["合集不存在", "小节已删除", "小节 id 无效", "section not found"],
)
def test_a_stale_season_id_is_reported_as_a_missing_resource(message: str) -> None:
    """合集/小节 id 失效不是投稿失败，也不该建议重试同一个 id。"""
    client = FakeClient({"code": 20001, "message": message})
    with pytest.raises(ResourceNotFoundError) as excinfo:
        remove_from_season(client, 1)

    error = excinfo.value
    assert error.code is UploadErrorCode.RESOURCE_NOT_FOUND
    assert "投稿" not in str(error)
    assert f"message={message}" in error.detail
    assert RecoveryAction.RETRY not in error.recovery_actions


def test_an_unknown_season_failure_no_longer_says_upload_failed() -> None:
    """兜底口径：用户在管合集，界面不能弹「投稿失败」。"""
    client = FakeClient({"code": 99999, "message": "服务异常"})
    with pytest.raises(SeasonOperationFailedError) as excinfo:
        add_to_season(client, 1, [{"aid": 1}])

    error = excinfo.value
    assert error.code is UploadErrorCode.SEASON_OP_FAILED
    assert str(error) == "合集操作失败，请稍后重试。"
    assert "投稿" not in str(error)
    assert error.detail == "code=99999, message=服务异常"


def test_a_season_field_problem_is_still_a_meta_problem() -> None:
    """正向对照：不是所有非零 code 都被吞成「资源不存在」。"""
    client = FakeClient({"code": 20001, "message": "小节标题过长"})
    with pytest.raises(MetaInvalidError):
        sort_season_episodes(client, 1, 2, [{"id": 3, "sort": 1}])


def test_missing_code_field_is_upload_failed() -> None:
    client = FakeClient({"data": {}})
    with pytest.raises(UploadFailedError):
        list_seasons(client)


def test_data_not_an_object_is_upload_failed() -> None:
    client = FakeClient({"code": 0, "data": None})
    with pytest.raises(UploadFailedError):
        get_video_info(client, 1)


def test_seasons_not_a_list_is_upload_failed() -> None:
    client = FakeClient(_ok({"seasons": "nope"}))
    with pytest.raises(UploadFailedError):
        list_seasons(client)


def test_transport_error_propagates_unchanged() -> None:
    """client.request_json 已经把传输错误翻译过了，这里不得再包一层。"""
    from media_sink.errors import NetworkError

    original = NetworkError(detail="ConnectionError")
    client = FakeClient([original])
    with pytest.raises(NetworkError) as excinfo:
        list_seasons(client)
    assert excinfo.value is original


# --------------------------------------------------------------------------- #
# 未登录前置校验：写操作必须在发请求之前就抛错
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda c: add_to_season(c, 1, [{"aid": 1}]), id="add_to_season"),
        pytest.param(lambda c: remove_from_season(c, 1), id="remove_from_season"),
        pytest.param(
            lambda c: sort_season_episodes(c, 1, 2, [{"id": 3, "sort": 1}]),
            id="sort_season_episodes",
        ),
    ],
)
def test_write_operations_require_login_before_any_request(call: Any) -> None:
    client = FakeClient([], csrf="")
    with pytest.raises(NotLoggedInError):
        call(client)
    # 关键断言：一个带空 csrf 的请求都没有发出去。
    assert client.calls == []


def test_read_operations_work_without_login() -> None:
    client = FakeClient([_seasons_page([]), _ok({"episodes": []}), _ok({"title": "T"})], csrf="")
    assert list_seasons(client) == ()
    assert get_season_section(client, 1).episodes == ()
    assert get_video_info(client, 1) == {"title": "T"}
    assert len(client.calls) == 3


def test_empty_episode_and_sort_lists_are_rejected_before_request() -> None:
    client = FakeClient([])
    with pytest.raises(UploadFailedError):
        add_to_season(client, 1, [])
    with pytest.raises(UploadFailedError):
        sort_season_episodes(client, 1, 2, [])
    assert client.calls == []


# --------------------------------------------------------------------------- #
# 分页
# --------------------------------------------------------------------------- #
def test_list_all_seasons_walks_every_page() -> None:
    client = FakeClient(
        [
            _seasons_page([_season_entry(1, 11), _season_entry(2, 22)], total=5),
            _seasons_page([_season_entry(3, 33), _season_entry(4, 44)], total=5),
            _seasons_page([_season_entry(5, 55)], total=5),
        ]
    )
    result = list_all_seasons(client, ps=2)

    assert [season.season_id for season in result] == [1, 2, 3, 4, 5]
    assert [call["params"]["pn"] for call in client.calls] == [1, 2, 3]
    assert {call["params"]["ps"] for call in client.calls} == {2}


def test_list_all_seasons_stops_on_total_even_if_page_is_full() -> None:
    client = FakeClient(
        [_seasons_page([_season_entry(1, 11), _season_entry(2, 22)], total=2)]
    )
    result = list_all_seasons(client, ps=2)

    assert len(result) == 2
    assert len(client.calls) == 1


def test_list_all_seasons_stops_on_short_page_without_total() -> None:
    client = FakeClient([_seasons_page([_season_entry(1, 11)])])
    assert len(list_all_seasons(client, ps=30)) == 1
    assert len(client.calls) == 1


def test_list_all_seasons_stops_on_empty_first_page() -> None:
    client = FakeClient([_seasons_page([])])
    assert list_all_seasons(client) == ()
    assert len(client.calls) == 1


def test_list_all_seasons_page_cap_stops_a_server_that_ignores_pn() -> None:
    """服务端永远返回满页时，必须靠页数上限收住，而不是死循环。"""
    always_full = [_seasons_page([_season_entry(1, 11)], total=999) for _ in range(50)]
    client = FakeClient(always_full)

    result = list_all_seasons(client, ps=1, max_pages=4)

    assert len(client.calls) == 4
    assert len(result) == 4


def test_list_all_seasons_cap_is_clamped_to_the_module_ceiling() -> None:
    client = FakeClient([_seasons_page([])])
    list_all_seasons(client, max_pages=10**6)
    assert len(client.calls) == 1  # 首页即空，直接停；上限不会被放大到无穷

    assert MAX_SEASON_PAGES == 100


def test_list_all_seasons_rejects_invalid_page_size() -> None:
    client = FakeClient([])
    with pytest.raises(UploadFailedError):
        list_all_seasons(client, ps=0)
    assert client.calls == []


def test_list_all_seasons_warns_when_the_cap_fires(caplog: Any) -> None:
    client = FakeClient([_seasons_page([_season_entry(1, 11)], total=999) for _ in range(3)])
    with caplog.at_level("WARNING", logger=seasons_mod.__name__):
        list_all_seasons(client, ps=1, max_pages=3)

    assert any("cap" in record.message for record in caplog.records)


# --------------------------------------------------------------------------- #
# 日志脱敏
# --------------------------------------------------------------------------- #
def test_rejection_log_only_carries_allow_listed_fields(caplog: Any) -> None:
    client = FakeClient(
        {
            "code": -999,
            "message": "boom",
            "data": {"cookie": "SESSDATA=super-secret"},
            "csrf": CSRF,
        }
    )
    with caplog.at_level("WARNING", logger=seasons_mod.__name__):
        with pytest.raises(BiliUploadError):
            remove_from_season(client, 1)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "code" in logged
    assert "SESSDATA" not in logged
    assert CSRF not in logged
