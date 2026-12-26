"""``media_sink`` 纯函数层的默认 lane 用例。

只覆盖不碰网络、不起子进程、不建窗口的部分：DTO 归一化与校验、设置
round-trip、API 响应分类、封面裁剪几何，以及投稿 payload 的字段映射。
封面模块只测 ``compute_crop`` 与 ``_resolve_tool`` 的路径解析——真正调
ffmpeg 的两个入口属于 serial lane 的范畴，本文件一律不碰。

``media_sink.upload_service`` 只测不做 IO 的部分：``UploadService.__init__``
不碰网络也不碰磁盘，因此线路/线程数的解析可以直接构造服务来测。
"""

from __future__ import annotations

import dataclasses
import os

import pytest

from media_sink import (
    MAX_DESCRIPTION_LENGTH,
    MAX_TAG_COUNT,
    MAX_TAG_LENGTH,
    MAX_TITLE_LENGTH,
    SCHEDULE_MIN_LEAD_SECONDS,
    SUPPORTED_LINES,
    DEFAULT_UPLOAD_SETTINGS,
    ArchiveMeta,
    CookieExpiredError,
    MetaInvalidError,
    RecoveryAction,
    TagInvalidError,
    ToolNotFoundError,
    UploadErrorCode,
    UploadFailedError,
    UploadSelection,
    UploadService,
    UploadSettings,
    classify_bili_response,
    load_upload_settings,
    normalize_archive_meta,
    tags_to_payload,
    upload_settings_to_mapping,
    validate_archive_meta,
)
from media_sink import errors, upload_service
from media_sink.bili.client import build_submit_payload
from media_sink.cover_builder import _resolve_tool, compute_crop
from media_sink.errors import CoverFailedError


# 注入用的固定时钟：必须远离真实墙钟，这样「用了注入值还是用了 time.time()」
# 在断言里是可区分的（真实时间戳早已远大于这个数）。
FIXED_NOW = 1_000_000.0


def _meta(**overrides) -> ArchiveMeta:
    base = dict(
        title="示例标题",
        tid=122,
        tags=("标签一",),
        copyright=2,
        source="https://example.test/video",
    )
    base.update(overrides)
    return ArchiveMeta(**base)


# ----------------------------------------------------- normalize_archive_meta


def test_normalize_strips_title_and_source() -> None:
    normalized = normalize_archive_meta(
        _meta(title="  带空白的标题  ", source="  https://example.test/v  "),
        now=FIXED_NOW,
    )

    assert normalized.title == "带空白的标题"
    assert normalized.source == "https://example.test/v"


def test_normalize_drops_blank_tags_and_deduplicates_in_order() -> None:
    normalized = normalize_archive_meta(
        _meta(tags=("  甲  ", "", "   ", "乙", "甲", "丙", "乙")),
        now=FIXED_NOW,
    )

    assert normalized.tags == ("甲", "乙", "丙")


def test_normalize_casefolds_duplicate_tags_after_stripping_and_preserves_original() -> None:
    original = _meta(
        tags=(" MineCraft ", "minecraft", "MINECRAFT", "DrDonut", "drdonut", "DrDonut Clips")
    )

    normalized = normalize_archive_meta(original, now=FIXED_NOW)

    assert normalized.tags == ("MineCraft", "DrDonut", "DrDonut Clips")
    assert original.tags == (
        " MineCraft ",
        "minecraft",
        "MINECRAFT",
        "DrDonut",
        "drdonut",
        "DrDonut Clips",
    )


def test_normalize_keeps_the_original_meta_untouched() -> None:
    """DTO 是 frozen 的，归一化必须返回新对象而不是就地改。"""
    original = _meta(title="  空白  ", tags=("甲", "甲"))

    normalized = normalize_archive_meta(original, now=FIXED_NOW)

    assert original.title == "  空白  "
    assert original.tags == ("甲", "甲")
    assert normalized is not original


@pytest.mark.parametrize(
    "offset, expected_kept",
    [
        (-3600, False),  # 已经过去的时间
        (0, False),
        (SCHEDULE_MIN_LEAD_SECONDS, False),  # 恰好 4 小时：边界属于「太近」
        (SCHEDULE_MIN_LEAD_SECONDS + 1, True),
        (SCHEDULE_MIN_LEAD_SECONDS + 86400, True),
    ],
)
def test_normalize_clears_a_schedule_closer_than_the_minimum_lead(
    offset: int, expected_kept: bool
) -> None:
    dtime = int(FIXED_NOW) + offset

    normalized = normalize_archive_meta(_meta(dtime=dtime), now=FIXED_NOW)

    assert normalized.dtime == (dtime if expected_kept else None)


def test_normalize_uses_the_injected_clock_not_the_wall_clock() -> None:
    """``now=0`` 下 20000 秒的定时必须保留；用真实时钟的话它早就过期被清掉了。

    这是「时钟真的被注入」的正向对照：同一个 ``dtime`` 在不注入 ``now``
    时会被清成 ``None``。
    """
    meta = _meta(dtime=20_000)

    assert normalize_archive_meta(meta, now=0).dtime == 20_000
    assert normalize_archive_meta(meta).dtime is None


def test_normalize_leaves_a_none_schedule_alone() -> None:
    assert normalize_archive_meta(_meta(dtime=None), now=FIXED_NOW).dtime is None


# ------------------------------------------------------ validate_archive_meta


def test_validate_accepts_a_well_formed_reprint() -> None:
    result = validate_archive_meta(_meta())

    assert result.valid
    assert result.errors == ()


@pytest.mark.parametrize("title", ["", "   ", "\t\n"])
def test_validate_rejects_an_empty_title(title: str) -> None:
    result = validate_archive_meta(_meta(title=title))

    assert not result.valid
    assert any("标题不能为空" in error for error in result.errors)


def test_validate_rejects_an_over_long_title() -> None:
    result = validate_archive_meta(_meta(title="标" * (MAX_TITLE_LENGTH + 1)))

    assert not result.valid
    assert any(str(MAX_TITLE_LENGTH) in error for error in result.errors)


def test_validate_accepts_a_title_exactly_at_the_limit() -> None:
    assert validate_archive_meta(_meta(title="标" * MAX_TITLE_LENGTH)).valid


@pytest.mark.parametrize("tid", [0, -1, -122])
def test_validate_rejects_a_non_positive_tid(tid: int) -> None:
    result = validate_archive_meta(_meta(tid=tid))

    assert not result.valid
    assert any("分区" in error for error in result.errors)


@pytest.mark.parametrize("copyright_value", [0, 3, -1, 99])
def test_validate_rejects_an_unknown_copyright(copyright_value: int) -> None:
    result = validate_archive_meta(_meta(copyright=copyright_value))

    assert not result.valid
    assert any("版权类型" in error for error in result.errors)


@pytest.mark.parametrize("source", ["", "   ", "\t"])
def test_validate_rejects_a_reprint_without_a_source(source: str) -> None:
    """本项目相对上游的强校验差异：上游让服务端回落到直播间地址，这里直接拒绝。"""
    result = validate_archive_meta(_meta(copyright=2, source=source))

    assert not result.valid
    assert any("转载来源" in error for error in result.errors)


def test_validate_allows_an_original_archive_without_a_source() -> None:
    """``copyright == 1``（自制）不需要来源，强校验不能误伤它。"""
    assert validate_archive_meta(_meta(copyright=1, source="")).valid


def test_validate_rejects_an_empty_tag_list() -> None:
    result = validate_archive_meta(_meta(tags=()))

    assert not result.valid
    assert any("至少需要一个标签" in error for error in result.errors)


def test_validate_rejects_a_tag_list_that_is_only_blanks() -> None:
    result = validate_archive_meta(_meta(tags=("", "   ")))

    assert not result.valid
    assert any("至少需要一个标签" in error for error in result.errors)


def test_validate_rejects_too_many_tags() -> None:
    tags = tuple(f"标签{index}" for index in range(MAX_TAG_COUNT + 1))

    result = validate_archive_meta(_meta(tags=tags))

    assert not result.valid
    assert any("标签数量" in error for error in result.errors)


def test_validate_accepts_exactly_the_maximum_tag_count() -> None:
    tags = tuple(f"标签{index}" for index in range(MAX_TAG_COUNT))

    assert validate_archive_meta(_meta(tags=tags)).valid


def test_validate_rejects_an_over_long_single_tag() -> None:
    long_tag = "标" * (MAX_TAG_LENGTH + 1)

    result = validate_archive_meta(_meta(tags=(long_tag,)))

    assert not result.valid
    assert any(long_tag in error for error in result.errors)


def test_validate_warns_about_duplicate_or_blank_tags_without_failing() -> None:
    result = validate_archive_meta(_meta(tags=("甲", "甲", "")))

    assert result.valid
    assert any("重复或空白标签" in warning for warning in result.warnings)


def test_validate_warns_about_casefold_duplicate_tags_without_failing() -> None:
    result = validate_archive_meta(_meta(tags=("MineCraft", "minecraft")))

    assert result.valid
    assert any("重复或空白标签" in warning for warning in result.warnings)


def test_validate_warns_about_a_missing_cover_without_failing() -> None:
    result = validate_archive_meta(_meta(cover_path="   "))

    assert result.valid
    assert any("未指定封面" in warning for warning in result.warnings)


def test_validate_rejects_an_over_long_description() -> None:
    """简介超限允许草稿保留，但任何实际投稿都必须在共享校验层被拦住。"""
    result = validate_archive_meta(_meta(desc="字" * (MAX_DESCRIPTION_LENGTH + 1)))

    assert not result.valid
    assert any("简介" in error for error in result.errors)


def test_validate_does_not_count_whitespace_towards_the_description_limit() -> None:
    """与表单里的字数提示同一口径：空格、换行都不算。"""
    padded = ("字" + " \n\t") * MAX_DESCRIPTION_LENGTH

    result = validate_archive_meta(_meta(desc=padded))

    assert result.valid
    assert not any("简介" in error for error in result.errors)


def test_validate_collects_every_error_at_once() -> None:
    """一次校验要把所有问题都报出来，而不是让用户改一条再撞下一条。"""
    result = validate_archive_meta(
        ArchiveMeta(title="", tid=0, tags=(), copyright=7, source="")
    )

    assert not result.valid
    assert len(result.errors) == 4


# --------------------------------------------------------------- tags_to_payload


def test_tags_to_payload_joins_with_commas() -> None:
    assert tags_to_payload(("甲", "乙", "丙")) == "甲,乙,丙"


def test_tags_to_payload_of_an_empty_tuple_is_an_empty_string() -> None:
    assert tags_to_payload(()) == ""


def test_tags_to_payload_accepts_any_iterable() -> None:
    assert tags_to_payload(iter(["甲", "乙"])) == "甲,乙"


# ------------------------------------------------------------------- settings


def test_every_settings_field_survives_the_mapping_round_trip() -> None:
    """``UploadSettings`` 的 docstring 明确要求：没有只读字段。"""
    field_names = {field.name for field in dataclasses.fields(UploadSettings)}

    assert field_names == set(upload_settings_to_mapping(DEFAULT_UPLOAD_SETTINGS))


def test_default_settings_round_trip_is_the_identity() -> None:
    mapping = upload_settings_to_mapping(DEFAULT_UPLOAD_SETTINGS)

    assert load_upload_settings(mapping) == DEFAULT_UPLOAD_SETTINGS


def test_a_fully_populated_settings_object_round_trips_unchanged() -> None:
    settings = UploadSettings(
        default_tid=21,
        default_copyright=1,
        default_tags=("知识", "科技"),
        default_source="https://example.test/source",
        line="bda2",
        threads=8,
        credential_dir="D:/state/bili_upload",
    )

    assert load_upload_settings(upload_settings_to_mapping(settings)) == settings


def test_load_settings_from_none_returns_the_defaults() -> None:
    assert load_upload_settings(None) == DEFAULT_UPLOAD_SETTINGS


def test_load_settings_from_a_non_mapping_returns_the_defaults() -> None:
    assert load_upload_settings(["not", "a", "mapping"]) == DEFAULT_UPLOAD_SETTINGS


def test_unknown_keys_are_dropped_instead_of_carried_along() -> None:
    settings = load_upload_settings({"threads": 5, "totally_unknown": "value"})

    assert settings.threads == 5
    assert "totally_unknown" not in upload_settings_to_mapping(settings)


@pytest.mark.parametrize("raw", ["abc", None, [], {}, object()])
def test_an_unparsable_tid_falls_back_to_the_default(raw) -> None:
    assert load_upload_settings({"default_tid": raw}).default_tid == (
        DEFAULT_UPLOAD_SETTINGS.default_tid
    )


def test_a_boolean_never_counts_as_an_integer_setting() -> None:
    """``bool`` 是 ``int`` 的子类；写进 threads 会变成 1 而不是「非法」。"""
    assert load_upload_settings({"threads": True}).threads == DEFAULT_UPLOAD_SETTINGS.threads


@pytest.mark.parametrize(
    "raw, expected",
    [(999, 16), (17, 16), (16, 16), (0, 1), (-5, 1), ("7", 7)],
)
def test_threads_are_clamped_into_the_supported_range(raw, expected: int) -> None:
    assert load_upload_settings({"threads": raw}).threads == expected


@pytest.mark.parametrize("raw, expected", [(0, 1), (999_999, 100_000)])
def test_the_tid_is_clamped_rather_than_rejected(raw: int, expected: int) -> None:
    assert load_upload_settings({"default_tid": raw}).default_tid == expected


@pytest.mark.parametrize("raw, expected", [(1, 1), (2, 2), ("1", 1)])
def test_a_valid_copyright_is_kept(raw, expected: int) -> None:
    assert load_upload_settings({"default_copyright": raw}).default_copyright == expected


@pytest.mark.parametrize("raw", [0, -3, 3, 99, "nonsense", None, True, False])
def test_an_out_of_range_copyright_falls_back_and_never_clamps(raw) -> None:
    """越界的 copyright 必须回落默认值，绝不能被钳制。

    钳制会把 0 / -3 变成 1（自制），而自制稿在 ``validate_archive_meta`` 里是
    豁免「转载必须填来源」这条强校验的——一个损坏的设置就能把转载稿静默重分类
    成自制稿并绕过校验。回落到默认值才能让更严的那条分支继续生效。
    """
    loaded = load_upload_settings({"default_copyright": raw}).default_copyright
    assert loaded == DEFAULT_UPLOAD_SETTINGS.default_copyright
    assert loaded in (1, 2)


@pytest.mark.parametrize("raw", [1, 2, "1", "2"])
def test_a_valid_copyright_is_kept(raw) -> None:
    """反向护栏：合法值不能被上面的回落逻辑误伤。"""
    assert load_upload_settings({"default_copyright": raw}).default_copyright == int(raw)


@pytest.mark.parametrize("line", SUPPORTED_LINES)
def test_every_supported_line_is_accepted(line: str) -> None:
    assert load_upload_settings({"line": line}).line == line


@pytest.mark.parametrize("raw", ["nope", "", "  ", 3, None, "auto"])
def test_an_unsupported_line_falls_back_to_auto(raw) -> None:
    """``"auto"`` 小写也不在白名单里——匹配是区分大小写的。"""
    assert load_upload_settings({"line": raw}).line == DEFAULT_UPLOAD_SETTINGS.line


def test_tags_drop_blanks_and_non_strings() -> None:
    settings = load_upload_settings({"default_tags": ["  甲  ", "", 7, None, "乙"]})

    assert settings.default_tags == ("甲", "乙")


@pytest.mark.parametrize("raw", ["甲,乙", 7, None, {"甲": 1}])
def test_a_non_sequence_tag_value_falls_back_to_the_default(raw) -> None:
    assert load_upload_settings({"default_tags": raw}).default_tags == (
        DEFAULT_UPLOAD_SETTINGS.default_tags
    )


def test_string_settings_are_stripped() -> None:
    settings = load_upload_settings(
        {"default_source": "  https://example.test  ", "credential_dir": "  D:/state  "}
    )

    assert settings.default_source == "https://example.test"
    assert settings.credential_dir == "D:/state"


# ------------------------------------------------------- classify_bili_response


def test_minus_101_is_an_expired_session() -> None:
    error = classify_bili_response(-101, "账号未登录")

    assert isinstance(error, CookieExpiredError)
    assert error.code is UploadErrorCode.COOKIE_EXPIRED
    assert RecoveryAction.REFRESH_CREDENTIAL in error.recovery_actions
    assert error.detail == "code=-101, message=账号未登录"


def test_minus_400_is_a_metadata_problem() -> None:
    error = classify_bili_response(-400, "请求错误")

    assert isinstance(error, MetaInvalidError)
    assert error.code is UploadErrorCode.META_INVALID
    assert RecoveryAction.EDIT_META in error.recovery_actions
    assert error.detail == "code=-400, message=请求错误"


def test_a_tag_message_is_classified_before_the_minus_400_code() -> None:
    """如实记录顺序：消息 token 先于 ``-400`` 的数值判据被检查。"""
    error = classify_bili_response(-400, "标签不合法")

    assert isinstance(error, TagInvalidError)
    assert error.code is UploadErrorCode.TAG_INVALID


def test_an_unknown_code_falls_back_to_upload_failed() -> None:
    error = classify_bili_response(99999, "unexpected server hiccup")

    assert type(error) is UploadFailedError
    assert error.code is UploadErrorCode.UPLOAD_FAILED
    assert "99999" in error.detail
    assert "unexpected server hiccup" in error.detail
    # 口径：message 是固定中文文案，原始信息只走 detail，不再被提升成 message。
    assert str(error) == "投稿失败，请稍后重试。"
    assert "unexpected server hiccup" not in str(error)


def test_an_unknown_code_with_an_empty_message_still_carries_the_code() -> None:
    error = classify_bili_response(4242, "")

    assert type(error) is UploadFailedError
    assert error.detail == "code=4242, message="


@pytest.mark.parametrize(
    "message, expected_code",
    [
        ("账号未登录", UploadErrorCode.NOT_LOGGED_IN),
        ("not logged in", UploadErrorCode.NOT_LOGGED_IN),
        ("登录状态失效", UploadErrorCode.COOKIE_EXPIRED),
        ("csrf 校验失败", UploadErrorCode.COOKIE_EXPIRED),
        ("请求过于频繁", UploadErrorCode.RATE_LIMITED),
        ("rate limit exceeded", UploadErrorCode.RATE_LIMITED),
        ("标签含有敏感词", UploadErrorCode.TAG_INVALID),
        ("标题不合法", UploadErrorCode.META_INVALID),
        ("封面尺寸不符合要求", UploadErrorCode.META_INVALID),
    ],
)
def test_message_tokens_drive_the_fallback_classification(
    message: str, expected_code: UploadErrorCode
) -> None:
    """``code == 0`` 之外的失败在上游只有文本，token 匹配是唯一的判据。"""
    assert classify_bili_response(1, message).code is expected_code


def test_the_code_wins_over_a_message_token() -> None:
    """``-101`` 在 token 匹配之前判定，限流文案也不会改变结论。"""
    assert classify_bili_response(-101, "请求过于频繁").code is UploadErrorCode.COOKIE_EXPIRED


# ------------------------------------------- classify_bili_response 的上下文区分

#: 覆盖投稿口径每一条判据的样本；下面两条回归护栏都用它。
_UPLOAD_BASELINE = [
    (-101, "账号未登录", UploadErrorCode.COOKIE_EXPIRED),
    (1, "账号未登录", UploadErrorCode.NOT_LOGGED_IN),
    (1, "not logged in", UploadErrorCode.NOT_LOGGED_IN),
    (1, "登录状态失效", UploadErrorCode.COOKIE_EXPIRED),
    (1, "csrf 校验失败", UploadErrorCode.COOKIE_EXPIRED),
    (1, "请求过于频繁", UploadErrorCode.RATE_LIMITED),
    (1, "rate limit exceeded", UploadErrorCode.RATE_LIMITED),
    (1, "标签含有敏感词", UploadErrorCode.TAG_INVALID),
    (1, "tag rejected", UploadErrorCode.TAG_INVALID),
    (-400, "请求错误", UploadErrorCode.META_INVALID),
    (-400, "标签不合法", UploadErrorCode.TAG_INVALID),
    (1, "标题不合法", UploadErrorCode.META_INVALID),
    (1, "封面尺寸不符合要求", UploadErrorCode.META_INVALID),
    (99999, "unexpected server hiccup", UploadErrorCode.UPLOAD_FAILED),
    (4242, "", UploadErrorCode.UPLOAD_FAILED),
    # 新加的资源类 token 绝不能渗进默认口径。
    (20001, "稿件不存在", UploadErrorCode.UPLOAD_FAILED),
    (20001, "小节 id 无效", UploadErrorCode.UPLOAD_FAILED),
]


@pytest.mark.parametrize(
    "code, message, expected_code",
    _UPLOAD_BASELINE,
    ids=[f"{code}-{message or 'empty'}" for code, message, _ in _UPLOAD_BASELINE],
)
def test_omitting_the_context_reproduces_the_original_upload_mapping(
    code: int, message: str, expected_code: UploadErrorCode
) -> None:
    """回归护栏：``context`` 是后加的可选参数。

    ``client.py`` / ``upload_service.py`` / ``credential.py`` / ``categories.py``
    这些既有调用点全都不传它，因此**不传** ``context`` 时的结论必须与加参数之前
    逐条一致；这张表覆盖了投稿口径的每一条判据。
    """
    error = classify_bili_response(code, message)

    assert error.code is expected_code
    assert error.detail == f"code={code}, message={message}"


@pytest.mark.parametrize("code, message, expected_code", _UPLOAD_BASELINE)
def test_the_default_context_is_the_upload_context(
    code: int, message: str, expected_code: UploadErrorCode
) -> None:
    """显式传 ``CONTEXT_UPLOAD`` 与不传必须完全等价。"""
    implicit = classify_bili_response(code, message)
    explicit = classify_bili_response(code, message, errors.CONTEXT_UPLOAD)

    assert type(implicit) is type(explicit)
    assert implicit.code is explicit.code is expected_code
    assert str(implicit) == str(explicit)
    assert implicit.detail == explicit.detail
    assert implicit.recovery_actions == explicit.recovery_actions


def test_an_unknown_context_string_degrades_to_the_upload_mapping() -> None:
    """分类函数走在失败路径上，不能因为一个拼错的上下文再抛一次。"""
    error = classify_bili_response(99999, "unexpected server hiccup", "not-a-context")

    assert type(error) is UploadFailedError


@pytest.mark.parametrize(
    "code, message",
    [
        (-400, "请求错误"),
        (86038, "二维码已失效"),
        (99999, "unexpected server hiccup"),
        (1, "标题不合法"),
        # 登录场景下「未登录」是前提而不是诊断，不能再劝用户「重新登录后再投稿」。
        (-101, "账号未登录"),
        (1, "not logged in"),
    ],
)
def test_the_login_context_reports_a_login_failure(code: int, message: str) -> None:
    error = classify_bili_response(code, message, errors.CONTEXT_LOGIN)

    assert type(error) is errors.LoginFailedError
    assert error.code is UploadErrorCode.LOGIN_FAILED
    assert "投稿" not in str(error)
    assert error.detail == f"code={code}, message={message}"


def test_the_login_context_still_recognises_rate_limiting() -> None:
    """限流是传输层性质，与「用户此刻在干什么」无关，登录场景同样成立。"""
    error = classify_bili_response(1, "请求过于频繁", errors.CONTEXT_LOGIN)

    assert error.code is UploadErrorCode.RATE_LIMITED


def test_the_same_code_maps_differently_per_context() -> None:
    """同一个服务端响应，在三个场景里得到三种语义。"""
    codes = {
        context: classify_bili_response(99999, "服务异常", context).code
        for context in (
            errors.CONTEXT_UPLOAD,
            errors.CONTEXT_LOGIN,
            errors.CONTEXT_SEASON,
        )
    }

    assert codes == {
        errors.CONTEXT_UPLOAD: UploadErrorCode.UPLOAD_FAILED,
        errors.CONTEXT_LOGIN: UploadErrorCode.LOGIN_FAILED,
        errors.CONTEXT_SEASON: UploadErrorCode.SEASON_OP_FAILED,
    }


@pytest.mark.parametrize(
    "message",
    [
        "合集不存在",
        "小节已删除",
        "找不到该剧集",
        "episode not found",
        "小节 id 无效",
        "无效的合集",
        "invalid section id",
    ],
)
def test_the_season_context_recognises_a_stale_id(message: str) -> None:
    error = classify_bili_response(20001, message, errors.CONTEXT_SEASON)

    assert type(error) is errors.ResourceNotFoundError
    assert error.code is UploadErrorCode.RESOURCE_NOT_FOUND


@pytest.mark.parametrize(
    "message",
    ["小节标题过长", "合集标题不合法"],
)
def test_a_season_field_problem_is_not_read_as_a_missing_resource(message: str) -> None:
    """正向对照：只有「资源名 + 无效/不存在」才算 id 失效，别的仍是字段问题。"""
    error = classify_bili_response(20001, message, errors.CONTEXT_SEASON)

    assert error.code is UploadErrorCode.META_INVALID


def test_the_season_context_keeps_minus_400_as_a_payload_problem() -> None:
    """上游 :939 记载 -400 是缺参数，不是 id 失效。"""
    error = classify_bili_response(-400, "请求错误", errors.CONTEXT_SEASON)

    assert error.code is UploadErrorCode.META_INVALID


def test_the_archive_context_recognises_a_stale_aid_but_keeps_upload_rules() -> None:
    not_found = classify_bili_response(20001, "稿件不存在", errors.CONTEXT_ARCHIVE)
    tag_problem = classify_bili_response(20001, "标签含有敏感词", errors.CONTEXT_ARCHIVE)
    unknown = classify_bili_response(20001, "", errors.CONTEXT_ARCHIVE)

    assert not_found.code is UploadErrorCode.RESOURCE_NOT_FOUND
    assert tag_problem.code is UploadErrorCode.TAG_INVALID
    assert unknown.code is UploadErrorCode.UPLOAD_FAILED


# --------------------------------------------------- 新增错误子类的固定口径


def test_archive_append_unsupported_never_offers_retry() -> None:
    error = errors.ArchiveAppendUnsupportedError("gap detail")

    assert error.code is UploadErrorCode.NOT_SUPPORTED
    assert error.code.value == "not_supported"
    assert str(error).startswith("暂不支持向已发布稿件追加分 P")
    assert error.detail == "gap detail"
    # 这条路永远走不通，给出 RETRY 就是骗用户。
    assert RecoveryAction.RETRY not in error.recovery_actions
    assert error.recovery_actions == (RecoveryAction.CANCEL,)


def test_archive_append_unsupported_is_a_proper_subclass() -> None:
    """硬约束：所有异常都必须是 ``BiliUploadError`` 的**子类**，不能是基类本身。"""
    error = errors.ArchiveAppendUnsupportedError()

    assert isinstance(error, errors.BiliUploadError)
    assert type(error) is not errors.BiliUploadError


def test_login_failed_points_at_a_fresh_qrcode() -> None:
    error = errors.LoginFailedError("code=-400, message=请求错误")

    assert error.code is UploadErrorCode.LOGIN_FAILED
    assert error.code.value == "login_failed"
    assert str(error) == "扫码登录失败，请重新生成二维码后再试。"
    assert error.detail == "code=-400, message=请求错误"
    # 登录场景不能再说「投稿失败」。
    assert "投稿" not in str(error)
    assert error.recovery_actions == (RecoveryAction.NEW_QRCODE, RecoveryAction.CANCEL)
    # 重发同一个已死的 auth_code 不会成功。
    assert RecoveryAction.RETRY not in error.recovery_actions


def test_resource_not_found_asks_the_user_to_pick_again() -> None:
    error = errors.ResourceNotFoundError("code=20001, message=合集不存在")

    assert error.code is UploadErrorCode.RESOURCE_NOT_FOUND
    assert error.code.value == "resource_not_found"
    assert str(error) == "目标不存在或已被删除，请刷新后重新选择。"
    assert error.detail == "code=20001, message=合集不存在"
    assert "投稿" not in str(error)
    # 同一个 id 再请求一次还是不存在。
    assert RecoveryAction.RETRY not in error.recovery_actions
    assert error.recovery_actions == (RecoveryAction.EDIT_META, RecoveryAction.CANCEL)


def test_season_operation_failed_is_the_season_catch_all() -> None:
    error = errors.SeasonOperationFailedError("code=99999, message=服务异常")

    assert error.code is UploadErrorCode.SEASON_OP_FAILED
    assert error.code.value == "season_op_failed"
    assert str(error) == "合集操作失败，请稍后重试。"
    assert error.detail == "code=99999, message=服务异常"
    assert "投稿" not in str(error)
    # 未知服务端故障重试是有意义的。
    assert error.recovery_actions == (RecoveryAction.RETRY, RecoveryAction.CANCEL)


def test_new_qrcode_is_a_distinct_recovery_action() -> None:
    assert RecoveryAction.NEW_QRCODE.value == "new_qrcode"
    assert RecoveryAction.NEW_QRCODE is not RecoveryAction.REFRESH_CREDENTIAL
    assert RecoveryAction.NEW_QRCODE is not RecoveryAction.RETRY


# ---------------------------------------------------------------- compute_crop


@pytest.mark.parametrize(
    "width, height",
    [(1920, 1080), (3840, 2160), (1280, 720), (2000, 1000), (4000, 1000)],
)
def test_a_wide_source_is_cropped_horizontally(width: int, height: int) -> None:
    crop_w, crop_h, crop_x, crop_y = compute_crop(width, height)

    assert crop_h == height, "横裁不该动高度"
    assert crop_y == 0
    assert crop_w < width
    assert crop_x > 0
    assert crop_x + crop_w <= width
    assert crop_w / crop_h == pytest.approx(1.6, abs=0.01)


@pytest.mark.parametrize(
    "width, height",
    [(1000, 1000), (800, 1000), (1080, 1920), (1600, 1200), (2000, 4000)],
)
def test_a_tall_source_is_cropped_vertically(width: int, height: int) -> None:
    crop_w, crop_h, crop_x, crop_y = compute_crop(width, height)

    assert crop_w == width, "纵裁不该动宽度"
    assert crop_x == 0
    assert crop_h < height
    assert crop_y > 0
    assert crop_y + crop_h <= height
    assert crop_w / crop_h == pytest.approx(1.6, abs=0.01)


@pytest.mark.parametrize("width, height", [(1600, 1000), (3200, 2000), (800, 500)])
def test_a_source_already_at_16_to_10_is_not_cropped(width: int, height: int) -> None:
    assert compute_crop(width, height) == (width, height, 0, 0)


@pytest.mark.parametrize(
    "width, height",
    [(1, 1), (2, 1), (1, 2), (3, 2), (10000, 1), (1, 10000), (10000, 2), (2, 10000)],
)
def test_a_degenerate_source_still_yields_a_crop_inside_the_frame(
    width: int, height: int
) -> None:
    """极端退化输入不追求 16:10，只要求结果落在源矩形内且至少 1x1。

    ffmpeg 的 ``crop`` 滤镜对越界或零尺寸会直接报错，所以这里的钳制是硬约束。
    """
    crop_w, crop_h, crop_x, crop_y = compute_crop(width, height)

    assert crop_w >= 1 and crop_h >= 1
    assert crop_x >= 0 and crop_y >= 0
    assert crop_x + crop_w <= width
    assert crop_y + crop_h <= height


def test_a_1x1_source_degenerates_to_itself() -> None:
    """如实记录：1x1 无法裁出 16:10，钳制之后原样返回。"""
    assert compute_crop(1, 1) == (1, 1, 0, 0)


@pytest.mark.parametrize("width, height", [(0, 100), (100, 0), (0, 0), (-1, 100), (100, -1)])
def test_non_positive_dimensions_are_rejected(width: int, height: int) -> None:
    with pytest.raises(CoverFailedError) as excinfo:
        compute_crop(width, height)

    assert excinfo.value.code is UploadErrorCode.COVER_FAILED
    # ``CoverFailedError`` 的面向用户消息是固定文案，尺寸只进 ``detail``。
    assert f"{width}x{height}" in excinfo.value.detail


# ------------------------------------------------------ build_submit_payload


def test_the_submit_payload_maps_every_field() -> None:
    meta = ArchiveMeta(
        title="标题",
        tid=122,
        tags=("甲", "乙"),
        copyright=2,
        source="https://example.test/v",
        desc="简介",
        dynamic="动态",
        cover_path="D:/covers/cover.jpg",
        dtime=1_700_000_000,
        open_subtitle=True,
    )
    videos = [{"title": "part1", "filename": "abc", "desc": ""}]

    payload = build_submit_payload(meta, videos=videos, cover_url="https://i.test/c.jpg")

    assert payload["copyright"] == 2
    assert payload["source"] == "https://example.test/v"
    assert payload["tid"] == 122
    assert payload["cover"] == "https://i.test/c.jpg"
    assert payload["title"] == "标题"
    assert payload["desc_format_id"] == 0
    assert payload["desc"] == "简介"
    assert payload["dynamic"] == "动态"
    assert payload["subtitle"] == {"open": 1, "lan": ""}
    assert payload["tag"] == "甲,乙"
    assert payload["videos"] == videos
    assert payload["dtime"] == 1_700_000_000


def test_the_subtitle_open_flag_is_an_int_not_a_bool() -> None:
    """``open`` 必须是 ``int``：JSON 里 ``true`` 与 ``1`` 不是同一个东西。"""
    payload = build_submit_payload(
        ArchiveMeta(title="t", tid=1, open_subtitle=False), videos=[], cover_url=""
    )

    assert payload["subtitle"]["open"] == 0
    assert type(payload["subtitle"]["open"]) is int


def test_the_payload_never_carries_the_unverified_fields() -> None:
    """上游把这三个字段注释掉了，没有可验证的 payload 形状，不能凭空发出去。"""
    payload = build_submit_payload(_meta(), videos=[], cover_url="")

    assert "interactive" not in payload
    assert "no_reprint" not in payload
    assert "charging_pay" not in payload
    assert "cover_path" not in payload, "本地封面路径是本机信息，不该出现在请求体里"


def test_the_payload_passes_a_none_schedule_through() -> None:
    payload = build_submit_payload(_meta(dtime=None), videos=[], cover_url="")

    assert payload["dtime"] is None


def test_the_payload_copies_the_video_list() -> None:
    """``videos`` 必须是拷贝：调用方之后改自己的列表不能改到已构造的 payload。"""
    videos = [{"filename": "a"}]

    payload = build_submit_payload(_meta(), videos=videos, cover_url="")
    videos.append({"filename": "b"})

    assert payload["videos"] == [{"filename": "a"}]


def test_an_empty_tag_tuple_becomes_an_empty_tag_string() -> None:
    payload = build_submit_payload(_meta(tags=()), videos=[], cover_url="")

    assert payload["tag"] == ""


# -------------------------------------------------------- ToolNotFoundError


def test_tool_not_found_carries_the_stable_code() -> None:
    error = ToolNotFoundError("ffmpeg", "detail text")

    assert error.code is UploadErrorCode.TOOL_NOT_FOUND
    assert error.code.value == "tool_not_found"
    assert "ffmpeg" in str(error)
    assert error.detail == "detail text"
    assert error.recovery_actions == (RecoveryAction.CANCEL,)
    # 找不到 ffmpeg 重试多少次都还是找不到。
    assert RecoveryAction.RETRY not in error.recovery_actions


def test_resolving_a_missing_override_path_raises_tool_not_found(tmp_path) -> None:
    """只做路径解析，不启动任何子进程。"""
    missing = tmp_path / "nowhere" / "ffmpeg.exe"

    with pytest.raises(ToolNotFoundError) as excinfo:
        _resolve_tool("ffmpeg", missing)

    assert excinfo.value.code is UploadErrorCode.TOOL_NOT_FOUND
    assert "ffmpeg" in str(excinfo.value)
    assert str(missing) in excinfo.value.detail


def test_resolving_a_directory_as_the_override_raises_tool_not_found(tmp_path) -> None:
    with pytest.raises(ToolNotFoundError):
        _resolve_tool("ffprobe", tmp_path)


def test_an_existing_override_path_is_returned_verbatim(tmp_path) -> None:
    """正向对照：解析逻辑本身是通的，上面两条不是「函数永远抛异常」。"""
    fake_tool = tmp_path / "ffmpeg.exe"
    fake_tool.write_bytes(b"not a real executable")

    assert _resolve_tool("ffmpeg", fake_tool) == fake_tool


def test_without_an_override_the_component_store_is_consulted(tmp_path, monkeypatch) -> None:
    """没有 override 时必须落到组件库。

    这里曾经写死项目根的 ``tools/ffmpeg.exe``。组件管理器把 ffmpeg 收编进
    ``local_data/components/`` 并删掉 ``tools/`` 里那份之后，那条兜底就永远落空：
    磁盘上装着可用的 ffmpeg，不经 GUI 注入路径的调用方却只拿得到 ToolNotFoundError。
    """

    package = tmp_path / "package"
    package.mkdir()
    executable = package / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    executable.write_bytes(b"not a real executable")

    class _Resolved:
        root = package

    class _Resolver:
        def resolve(self, component_id):
            assert component_id == "ffmpeg"
            return _Resolved()

    monkeypatch.setattr(
        "subforge_app.components.ComponentResolver", lambda *a, **k: _Resolver()
    )

    assert _resolve_tool("ffmpeg", None) == executable


# ------------------------------------------- errors: message / detail 口径


def _construct(error_class):
    """用统一的诊断文本构造一个错误实例。

    返回 ``(实例, 传入的 detail)``；``detail`` 为 ``None`` 表示该类不接受
    诊断信息（只有 ``CancelledError``）。
    """
    diagnostic = "diagnostic-payload code=-42"
    if error_class is errors.ToolNotFoundError:
        return error_class("ffmpeg", diagnostic), diagnostic
    if error_class is errors.CancelledError:
        return error_class(), None
    return error_class(diagnostic), diagnostic


def _all_error_classes() -> list[type]:
    return [
        value
        for value in vars(errors).values()
        if isinstance(value, type)
        and issubclass(value, errors.BiliUploadError)
        and value is not errors.BiliUploadError
    ]


def test_the_error_class_list_is_not_accidentally_empty() -> None:
    """正向对照：下面的遍历用例必须真的遍历到东西。"""
    assert len(_all_error_classes()) >= 15


@pytest.mark.parametrize("error_class", _all_error_classes(), ids=lambda cls: cls.__name__)
def test_every_error_uses_a_fixed_chinese_message_and_a_separate_detail(error_class) -> None:
    """``message`` 是固定中文文案，``detail`` 是诊断信息，两者都不能互相顶替。"""
    error, diagnostic = _construct(error_class)

    message = str(error)
    assert message, f"{error_class.__name__} 的用户文案不能为空"
    assert any("\u4e00" <= char <= "\u9fff" for char in message), "用户文案必须是中文"
    if diagnostic is None:
        assert error.detail == ""
        return
    assert error.detail == diagnostic
    assert message != error.detail
    assert diagnostic not in message, "诊断信息不得被提升进用户文案"


@pytest.mark.parametrize("error_class", _all_error_classes(), ids=lambda cls: cls.__name__)
def test_no_error_class_lets_the_detail_change_its_message(error_class) -> None:
    """回归护栏：曾经有几个类用 ``message = detail or 默认文案``。

    同一个类不管带什么 detail（包括空 detail），面向用户的文案必须一模一样。
    """
    if error_class is errors.CancelledError:
        pytest.skip("CancelledError 不接受 detail")
    if error_class is errors.ToolNotFoundError:
        variants = [
            error_class("ffmpeg", ""),
            error_class("ffmpeg", "one"),
            error_class("ffmpeg", "another"),
        ]
    else:
        variants = [error_class(""), error_class("one"), error_class("another")]

    assert len({str(error) for error in variants}) == 1


def test_meta_invalid_keeps_the_chinese_validation_list_in_the_detail() -> None:
    """校验清单是真正给用户看的东西，改口径之后必须完整落在 ``detail`` 里。"""
    result = validate_archive_meta(ArchiveMeta(title="", tid=0, tags=(), copyright=7, source=""))
    joined = "；".join(result.errors)

    error = MetaInvalidError(joined)

    assert str(error) == "稿件信息有误，请修改后重试。"
    assert error.detail == joined
    for single in result.errors:
        assert single in error.detail


def test_meta_invalid_from_a_server_response_also_keeps_its_detail() -> None:
    error = classify_bili_response(-400, "请求错误")

    assert str(error) == "稿件信息有误，请修改后重试。"
    assert error.detail == "code=-400, message=请求错误"


# ------------------------------------------------ UploadSelection 的 None 哨兵


def test_upload_selection_transport_fields_default_to_none() -> None:
    """``None`` 才能把「没设置」和「显式选了默认值」区分开。"""
    selection = UploadSelection(video_path="D:/v.mp4")

    assert selection.line is None
    assert selection.threads is None


def _service(**settings_overrides) -> UploadService:
    """构造一个 ``UploadService``：``__init__`` 不做任何 IO，无需打桩。"""
    return UploadService(UploadSettings(**settings_overrides))


def test_an_unset_line_falls_back_to_the_settings() -> None:
    service = _service(line="bda2")

    assert service._resolve_line(UploadSelection(video_path="v.mp4")) == "bda2"


def test_an_explicit_auto_line_overrides_a_non_auto_setting() -> None:
    """本次修正的关键回归护栏：旧实现下 selection 是指定不了 AUTO 的。"""
    service = _service(line="bda2")

    assert service._resolve_line(UploadSelection(video_path="v.mp4", line="AUTO")) == "AUTO"


@pytest.mark.parametrize("line", SUPPORTED_LINES)
def test_every_supported_line_can_be_selected_explicitly(line: str) -> None:
    service = _service(line="tx")

    assert service._resolve_line(UploadSelection(video_path="v.mp4", line=line)) == line


@pytest.mark.parametrize("line", ["nope", "", "   ", "auto", "BDA2"])
def test_an_unsupported_selected_line_falls_through_to_the_settings(line: str) -> None:
    """白名单是区分大小写的；不在名单里的值不算一次有效覆盖。"""
    service = _service(line="bda2")

    assert service._resolve_line(UploadSelection(video_path="v.mp4", line=line)) == "bda2"


def test_an_unsupported_setting_and_an_unset_selection_end_up_on_auto() -> None:
    """设置本身被绕过校验写坏时的兜底。"""
    service = _service()
    object.__setattr__(service.settings, "line", "garbage")

    assert service._resolve_line(UploadSelection(video_path="v.mp4")) == "AUTO"


def test_unset_threads_fall_back_to_the_settings() -> None:
    service = _service(threads=8)

    assert service._resolve_threads(UploadSelection(video_path="v.mp4")) == 8


def test_explicitly_selecting_the_upstream_default_thread_count_is_an_override() -> None:
    """``threads=3`` 与设置里的 8 不同：旧实现会把它当成「没设置」而返回 8。"""
    service = _service(threads=8)

    assert service._resolve_threads(UploadSelection(video_path="v.mp4", threads=3)) == 3


@pytest.mark.parametrize("raw, expected", [(999, 16), (17, 16), (16, 16), (1, 1), (0, 1), (-5, 1)])
def test_selected_threads_are_clamped_into_the_same_range_as_the_setting(
    raw: int, expected: int
) -> None:
    service = _service(threads=8)

    assert service._resolve_threads(UploadSelection(video_path="v.mp4", threads=raw)) == expected


def test_a_boolean_thread_count_is_not_treated_as_an_override() -> None:
    """``bool`` 是 ``int`` 的子类；``True`` 不能被当成 1 个线程的显式覆盖。"""
    service = _service(threads=8)

    assert service._resolve_threads(UploadSelection(video_path="v.mp4", threads=True)) == 8


def test_the_service_module_no_longer_carries_the_selection_default_probe() -> None:
    """启发式连同解释它的 ``_SELECTION_DEFAULTS`` 一起删掉了。"""
    assert not hasattr(upload_service, "_SELECTION_DEFAULTS")


# ------------------------------------------------------ 可中断的重试等待（B-06）
#
# merge 重试原本用 time.sleep(15)，取消只在循环头部检查，于是「点了取消/关闭」
# 最长要等 5 x 15 秒。改成等在 cancel_event 上之后，取消是毫秒级的。


def test_a_retry_wait_returns_normally_without_a_cancel_event() -> None:
    from media_sink.bili.client import _sleep_or_cancel

    _sleep_or_cancel(0.0, None)


def test_a_retry_wait_returns_normally_while_the_event_stays_clear() -> None:
    import threading

    from media_sink.bili.client import _sleep_or_cancel

    _sleep_or_cancel(0.01, threading.Event())


def test_a_retry_wait_raises_as_soon_as_cancellation_is_requested() -> None:
    import threading
    import time as real_time

    from media_sink.bili.client import MERGE_RETRY_SLEEP_SECONDS, _sleep_or_cancel

    cancel_event = threading.Event()
    threading.Timer(0.02, cancel_event.set).start()

    started = real_time.monotonic()
    with pytest.raises(errors.CancelledError):
        _sleep_or_cancel(MERGE_RETRY_SLEEP_SECONDS, cancel_event)

    assert real_time.monotonic() - started < 5, "取消必须打断等待本身，而不是等它睡完"
