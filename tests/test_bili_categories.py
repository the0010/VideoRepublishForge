"""B 站投稿分区加载边界的离线测试。"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from media_sink.bili.categories import (
    ArchiveCategory,
    fetch_archive_categories,
    parse_archive_categories,
)
from media_sink.bili.default_categories import (
    DEFAULT_ARCHIVE_CATEGORIES,
    category_display_name,
)
from media_sink.errors import (
    BiliUploadError,
    CookieExpiredError,
    UploadFailedError,
)


VALID_NODE = {"id": 1, "name": "动画"}
_MISSING = object()


class FakeClient:
    def __init__(
        self,
        result: Any,
        *,
        close_error: Exception | None = None,
    ) -> None:
        self.result = result
        self.close_error = close_error
        self.received_cookies: Any = _MISSING
        self.close_calls = 0

    def tid_archive(self, cookies=None):
        self.received_cookies = cookies
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


@pytest.mark.parametrize(
    "response",
    [
        {"code": 0, "data": {"typelist": [VALID_NODE]}},
        {"code": 0, "data": {"type_list": [VALID_NODE]}},
        {"code": 0, "data": [VALID_NODE]},
        {"code": 0, "typelist": [VALID_NODE]},
        {"code": 0, "type_list": [VALID_NODE]},
    ],
)
def test_parse_accepts_supported_response_shapes(response) -> None:
    assert parse_archive_categories(response) == (ArchiveCategory(1, "动画"),)


def test_parse_accepts_node_field_aliases_and_nested_children() -> None:
    response = {
        "code": "0",
        "data": {
            "typelist": [
                {
                    "tid": 10,
                    "typename": "  生活  ",
                    "sub": [{"typeid": "11", "type_name": " 日常 "}],
                },
                {
                    "typeid": 20,
                    "type_name": "知识",
                    "child": [{"tid": 21, "typename": "科学"}],
                },
                {
                    "id": 30,
                    "name": "音乐",
                    "type_list": [{"id": 31, "name": "原创音乐"}],
                },
            ]
        },
    }

    assert parse_archive_categories(response) == (
        ArchiveCategory(10, "生活", (ArchiveCategory(11, "日常"),)),
        ArchiveCategory(20, "知识", (ArchiveCategory(21, "科学"),)),
        ArchiveCategory(30, "音乐", (ArchiveCategory(31, "原创音乐"),)),
    )


def test_parse_drops_invalid_and_duplicate_nodes_in_encounter_order() -> None:
    response = {
        "code": 0,
        "data": {
            "typelist": [
                "不是节点",
                {"id": -1, "name": "负数"},
                {"id": True, "name": "布尔值"},
                {"id": 1, "name": "   "},
                {
                    "id": 0,
                    "name": "分组",
                    "children": [
                        {"id": 2, "name": "有效子分区"},
                        {"id": 2, "name": "重复子分区"},
                        {"id": 0, "name": "空分组"},
                    ],
                },
                {"id": 2, "name": "跨层重复"},
                {"id": 3, "name": "保留分区"},
                {"id": 3, "name": "重复分区"},
                {"id": 0, "name": "无子分区分组"},
            ]
        },
    }

    assert parse_archive_categories(response) == (
        ArchiveCategory(0, "分组", (ArchiveCategory(2, "有效子分区"),)),
        ArchiveCategory(3, "保留分区"),
    )


def test_archive_category_is_frozen_and_uses_slots() -> None:
    category = ArchiveCategory(1, "动画")

    with pytest.raises(FrozenInstanceError):
        category.name = "电影"

    assert not hasattr(category, "__dict__")


def test_nonzero_response_uses_existing_classification() -> None:
    with pytest.raises(CookieExpiredError) as excinfo:
        parse_archive_categories({"code": -101, "message": "登录状态失效"})

    assert excinfo.value.detail == "code=-101, message=登录状态失效"


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"code": "错误", "data": [VALID_NODE]},
        {"code": 0},
        {"code": 0, "data": {"typelist": "错误类型"}},
        {"code": 0, "data": []},
        {"code": 0, "data": [{"id": 0, "name": "空分组"}]},
    ],
)
def test_malformed_or_empty_response_raises_stable_error(response) -> None:
    with pytest.raises(UploadFailedError) as excinfo:
        parse_archive_categories(response)

    assert excinfo.value.detail == "archive category response is malformed or empty"


def test_malformed_response_detail_does_not_include_response_body() -> None:
    secret = "secret-response-body"

    with pytest.raises(UploadFailedError) as excinfo:
        parse_archive_categories({"code": 0, "data": {"unexpected": secret}})

    assert secret not in excinfo.value.detail
    assert secret not in str(excinfo.value)


def test_fetch_passes_cookie_object_and_closes_client() -> None:
    cookies = {"SESSDATA": "fake-session", "bili_jct": "fake-csrf"}
    client = FakeClient({"code": 0, "data": [VALID_NODE]})

    result = fetch_archive_categories(lambda: client, cookies)

    assert result == (ArchiveCategory(1, "动画"),)
    assert client.received_cookies is cookies
    assert client.received_cookies == cookies
    assert client.close_calls == 1


def test_fetch_close_failure_does_not_mask_success() -> None:
    client = FakeClient(
        {"code": 0, "data": [VALID_NODE]},
        close_error=RuntimeError("关闭失败"),
    )

    assert fetch_archive_categories(lambda: client) == (ArchiveCategory(1, "动画"),)
    assert client.close_calls == 1


def test_fetch_close_failure_does_not_mask_domain_error() -> None:
    original = CookieExpiredError("原始错误")
    client = FakeClient(original, close_error=RuntimeError("关闭失败"))

    with pytest.raises(CookieExpiredError) as excinfo:
        fetch_archive_categories(lambda: client)

    assert excinfo.value is original
    assert client.close_calls == 1


def test_fetch_translates_stray_exception_without_its_message() -> None:
    original = RuntimeError("secret-cookie-value")
    client = FakeClient(original)

    with pytest.raises(UploadFailedError) as excinfo:
        fetch_archive_categories(lambda: client)

    assert excinfo.value.detail == (
        "archive category loading failed during tid_archive: RuntimeError"
    )
    assert "secret-cookie-value" not in excinfo.value.detail
    assert excinfo.value.__cause__ is original
    assert client.close_calls == 1


def test_fetch_translates_factory_exception() -> None:
    original = ValueError("不应泄露")

    def failing_factory():
        raise original

    with pytest.raises(UploadFailedError) as excinfo:
        fetch_archive_categories(failing_factory)

    assert excinfo.value.detail == (
        "archive category loading failed during client creation: ValueError"
    )
    assert excinfo.value.__cause__ is original


@pytest.mark.parametrize("base_exception", [KeyboardInterrupt(), SystemExit(7)])
def test_fetch_does_not_translate_process_control_exceptions(base_exception) -> None:
    client = FakeClient(base_exception)

    with pytest.raises(type(base_exception)) as excinfo:
        fetch_archive_categories(lambda: client)

    assert excinfo.value is base_exception
    assert client.close_calls == 1


def test_builtin_catalog_is_a_unique_named_two_level_tree() -> None:
    assert DEFAULT_ARCHIVE_CATEGORIES

    seen: set[int] = set()
    for parent in DEFAULT_ARCHIVE_CATEGORIES:
        assert isinstance(parent, ArchiveCategory)
        assert parent.tid > 0 and parent.name.strip()
        assert parent.tid not in seen
        seen.add(parent.tid)
        assert parent.children
        for child in parent.children:
            assert child.tid > 0 and child.name.strip()
            assert child.children == ()
            assert child.tid not in seen
            seen.add(child.tid)


def test_display_name_resolves_known_tids_and_labels_unlisted_ones() -> None:
    assert category_display_name(122) == "知识 / 野生技能协会"
    assert category_display_name(17) == "游戏 / 单机游戏"
    assert category_display_name(999999) == "未收录分区（TID 999999）"
