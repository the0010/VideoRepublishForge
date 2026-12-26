"""``media_sink.bili.credential`` 的 Cookie 三向适配与凭据落盘用例。

假 Cookie 值一律带 ``do-not-log`` 字样：这样「值有没有漏进 sidecar / 日志 /
异常消息」的断言可以直接 ``assert VALUE not in text``，既不会误报，也不会
在真被写出去的时候悄悄放行。

落盘用例（``BiliCredentialStore``）全部标 ``@pytest.mark.serial``：它们做真实
文件读写与 ``os.replace`` 原子替换，属于 ``tests/README.md`` 里必须独占单进程
的那一类；目录一律来自 ``tmp_path``，绝不会碰项目的 ``state/``。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from media_sink.errors import CookieExpiredError, CookieInvalidError, CredentialNotFoundError
from subforge_app import local_data_paths
from media_sink.bili.credential import (
    BILI_DOMAINS,
    CREDENTIAL_FILENAME,
    DEFAULT_CREDENTIAL_SUBDIR,
    METADATA_FILENAME,
    REQUIRED_COOKIE_KEYS,
    BiliCredentialStore,
    CookieRecord,
    extract_sessdata_expiry,
    normalize_cookies,
    parse_cookie_records,
)


SESSDATA_VALUE = "fake-sessdata-value-do-not-log"
BILI_JCT_VALUE = "fake-bilijct-value-do-not-log"
DEDE_USER_ID_VALUE = "12345678"
CROSS_SITE_VALUE = "fake-youtube-sessdata-do-not-log"

#: 所有必需键齐全的一份扁平 Cookie，供落盘用例复用。
COMPLETE_COOKIES = {
    "SESSDATA": SESSDATA_VALUE,
    "bili_jct": BILI_JCT_VALUE,
    "DedeUserID": DEDE_USER_ID_VALUE,
}

#: 2030-01-01，用于「未过期」的 sidecar。
FUTURE_EXPIRY = 1_893_456_000.0


def _netscape_line(
    domain: str,
    name: str,
    value: str,
    *,
    expires: str = "0",
    http_only: bool = False,
) -> str:
    prefix = "#HttpOnly_" if http_only else ""
    return "\t".join([f"{prefix}{domain}", "TRUE", "/", "TRUE", expires, name, value])


def _netscape_text(*lines: str, header: bool = True) -> str:
    body = "\n".join(lines) + "\n"
    return ("# Netscape HTTP Cookie File\n" + body) if header else body


@pytest.fixture()
def store(tmp_path: Path) -> BiliCredentialStore:
    """凭据目录永远是本条用例私有的 ``tmp_path``。"""
    return BiliCredentialStore(tmp_path / "bili_upload")


# ============================================================ 形态 1：映射


def test_biliup_nested_cookie_info_is_flattened() -> None:
    raw = {
        "cookie_info": {
            "cookies": [
                {"name": "SESSDATA", "value": SESSDATA_VALUE},
                {"name": "bili_jct", "value": BILI_JCT_VALUE},
                {"name": "DedeUserID", "value": DEDE_USER_ID_VALUE},
            ]
        },
        "token_info": {"access_token": "ignored"},
    }

    assert normalize_cookies(raw) == COMPLETE_COOKIES


def test_an_already_flat_mapping_passes_through() -> None:
    assert normalize_cookies(dict(COMPLETE_COOKIES)) == COMPLETE_COOKIES


def test_a_flat_mapping_strips_values_and_drops_non_strings() -> None:
    raw = {
        "SESSDATA": f"  {SESSDATA_VALUE}  ",
        "bili_jct": BILI_JCT_VALUE,
        "DedeUserID": DEDE_USER_ID_VALUE,
        "expires_in": 2592000,  # 非字符串
        "blank": "   ",
        "   ": "orphan-key",
    }

    assert normalize_cookies(raw) == COMPLETE_COOKIES


def test_a_later_duplicate_name_wins() -> None:
    raw = {
        "cookie_info": {
            "cookies": [
                {"name": "SESSDATA", "value": "stale-value-do-not-log"},
                {"name": "SESSDATA", "value": SESSDATA_VALUE},
            ]
        }
    }

    assert normalize_cookies(raw) == {"SESSDATA": SESSDATA_VALUE}


def test_a_nested_cookie_info_that_is_not_a_list_is_rejected() -> None:
    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies({"cookie_info": {"cookies": {"SESSDATA": SESSDATA_VALUE}}})

    assert "dict" in excinfo.value.detail
    assert SESSDATA_VALUE not in excinfo.value.detail
    assert SESSDATA_VALUE not in str(excinfo.value)


def test_an_empty_flat_mapping_is_rejected() -> None:
    with pytest.raises(CookieInvalidError):
        normalize_cookies({})


# ============================================================ 形态 2：Netscape


def test_multi_line_netscape_text_is_parsed() -> None:
    text = _netscape_text(
        _netscape_line("bilibili.com", "SESSDATA", SESSDATA_VALUE, expires="1893456000"),
        _netscape_line(".bilibili.com", "bili_jct", BILI_JCT_VALUE),
        _netscape_line(".bilibili.com", "DedeUserID", DEDE_USER_ID_VALUE),
    )

    assert normalize_cookies(text) == COMPLETE_COOKIES


def test_a_http_only_prefixed_line_is_parsed_not_skipped() -> None:
    text = _netscape_text(
        _netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE, http_only=True),
    )

    assert normalize_cookies(text) == {"SESSDATA": SESSDATA_VALUE}


def test_a_plain_comment_line_is_skipped() -> None:
    text = _netscape_text(
        "# 这是一行注释",
        _netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE),
    )

    assert normalize_cookies(text) == {"SESSDATA": SESSDATA_VALUE}


def test_a_single_line_without_a_trailing_newline_is_still_text_not_a_path() -> None:
    """判据 3：没有换行、不是文件，但含制表符 → 当作单行 Netscape 内容。"""
    line = _netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE)

    assert "\n" not in line
    assert normalize_cookies(line) == {"SESSDATA": SESSDATA_VALUE}


def test_a_malformed_row_is_skipped_without_voiding_the_file() -> None:
    text = _netscape_text(
        "bilibili.com\tTRUE\t/\tTRUE",  # 字段不足 7
        "bilibili.com\tTRUE\t/\tMAYBE\t0\tjunk\tvalue",  # secure 字段非法
        _netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE),
    )

    assert normalize_cookies(text) == {"SESSDATA": SESSDATA_VALUE}


def test_netscape_text_without_any_cookie_row_is_rejected() -> None:
    with pytest.raises(CookieInvalidError):
        normalize_cookies("# Netscape HTTP Cookie File\n# 只有注释\n")


def test_a_str_path_to_a_netscape_file_is_read(tmp_path: Path) -> None:
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        _netscape_text(_netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE)),
        encoding="utf-8",
    )

    assert normalize_cookies(str(cookie_file)) == {"SESSDATA": SESSDATA_VALUE}


def test_a_path_object_to_a_netscape_file_is_read(tmp_path: Path) -> None:
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        _netscape_text(_netscape_line(".bilibili.com", "bili_jct", BILI_JCT_VALUE)),
        encoding="utf-8",
    )

    assert normalize_cookies(cookie_file) == {"bili_jct": BILI_JCT_VALUE}


def test_a_netscape_file_with_a_utf8_bom_is_read(tmp_path: Path) -> None:
    """记事本导出的 BOM 是常态，不能让第一行整行失效。"""
    cookie_file = tmp_path / "cookies-bom.txt"
    cookie_file.write_text(
        _netscape_text(_netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE)),
        encoding="utf-8-sig",
    )

    assert normalize_cookies(cookie_file) == {"SESSDATA": SESSDATA_VALUE}


def test_a_cross_site_cookie_with_the_same_name_is_filtered_out() -> None:
    """整浏览器导出的 cookies.txt 里，别站的同名 Cookie 绝不能顶掉 B 站的。"""
    text = _netscape_text(
        _netscape_line(".youtube.com", "SESSDATA", CROSS_SITE_VALUE),
        _netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE),
        _netscape_line(".example.test", "bili_jct", "fake-foreign-jct-do-not-log"),
        _netscape_line(".bilibili.com", "bili_jct", BILI_JCT_VALUE),
        _netscape_line(".bilibili.com", "DedeUserID", DEDE_USER_ID_VALUE),
    )

    flat = normalize_cookies(text)

    assert flat == COMPLETE_COOKIES
    assert CROSS_SITE_VALUE not in flat.values()


def test_the_cross_site_filter_survives_a_later_foreign_duplicate() -> None:
    """域过滤先于「后者覆盖前者」生效，顺序颠倒也必须留 B 站那条。"""
    text = _netscape_text(
        _netscape_line(".bilibili.com", "SESSDATA", SESSDATA_VALUE),
        _netscape_line(".youtube.com", "SESSDATA", CROSS_SITE_VALUE),
    )

    assert normalize_cookies(text) == {"SESSDATA": SESSDATA_VALUE}


@pytest.mark.parametrize("domain", BILI_DOMAINS)
def test_every_declared_bili_domain_and_its_subdomains_pass_the_filter(domain: str) -> None:
    text = _netscape_text(
        _netscape_line(f".{domain}", "SESSDATA", SESSDATA_VALUE),
        _netscape_line(f"passport.{domain}", "bili_jct", BILI_JCT_VALUE),
        _netscape_line(".youtube.com", "DedeUserID", "999-do-not-log"),
    )

    assert normalize_cookies(text) == {
        "SESSDATA": SESSDATA_VALUE,
        "bili_jct": BILI_JCT_VALUE,
    }


def test_a_purely_foreign_file_is_rejected_outright() -> None:
    """一条 B 站 Cookie 都没有时必须直接拒绝，不能退让成"接受全部"。

    曾经这里是 ``relevant or records``：过滤结果为空就回落到全部记录，于是一份
    纯 YouTube 的 cookies.txt 会被原样接受，同名的跨站 ``SESSDATA`` 直接穿过了
    这个函数存在的唯一理由（域过滤），只剩 ``save()`` 的必需键校验兜底。
    无域记录（形态 1 的扁平映射）仍然放行，所以这条只拦真正的外站 cookie jar。
    """
    text = _netscape_text(_netscape_line(".youtube.com", "SESSDATA", CROSS_SITE_VALUE))

    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies(text)

    # 拒绝路径同样不许回显 cookie 取值。
    assert CROSS_SITE_VALUE not in str(excinfo.value)
    assert CROSS_SITE_VALUE not in (excinfo.value.detail or "")


def test_a_flat_mapping_without_domains_still_passes() -> None:
    """反向护栏：形态 1 没有域信息，不能被上面的严格化误伤。"""
    assert normalize_cookies(
        {"SESSDATA": SESSDATA_VALUE, "bili_jct": BILI_JCT_VALUE}
    ) == {"SESSDATA": SESSDATA_VALUE, "bili_jct": BILI_JCT_VALUE}


# ============================================================ 形态 3：rookiepy


def _rookie(name: str, value: str, *, domain: str = ".bilibili.com", expires=None) -> dict:
    return {
        "domain": domain,
        "path": "/",
        "secure": True,
        "expires": expires,
        "name": name,
        "value": value,
        "http_only": True,
    }


def test_a_rookiepy_mapping_list_is_flattened() -> None:
    entries = [
        _rookie("SESSDATA", SESSDATA_VALUE, expires=int(FUTURE_EXPIRY)),
        _rookie("bili_jct", BILI_JCT_VALUE, expires=None),
        _rookie("DedeUserID", DEDE_USER_ID_VALUE, expires=0),
    ]

    assert normalize_cookies(entries) == COMPLETE_COOKIES


@pytest.mark.parametrize(
    "raw_expires, expected",
    [(int(FUTURE_EXPIRY), FUTURE_EXPIRY), (None, None), (0, None), (-1, None)],
)
def test_the_rookiepy_expiry_field_is_normalized(raw_expires, expected) -> None:
    """会话 Cookie（``None`` / ``0``）没有过期时间，不能被当成「已过期」。"""
    records = parse_cookie_records([_rookie("SESSDATA", SESSDATA_VALUE, expires=raw_expires)])

    assert records[0].expires == expected
    assert extract_sessdata_expiry([_rookie("SESSDATA", SESSDATA_VALUE, expires=raw_expires)]) == (
        expected
    )


def test_rookiepy_domains_are_normalized_to_a_bare_lowercase_host() -> None:
    records = parse_cookie_records([_rookie("SESSDATA", SESSDATA_VALUE, domain=".BiliBili.com")])

    assert records[0].domain == "bilibili.com"


def test_a_rookiepy_entry_without_a_usable_value_is_dropped() -> None:
    entries = [
        _rookie("empty", "   "),
        _rookie("missing", None),  # type: ignore[arg-type]
        _rookie("SESSDATA", SESSDATA_VALUE),
    ]

    assert normalize_cookies(entries) == {"SESSDATA": SESSDATA_VALUE}


def test_a_rookiepy_cross_site_entry_is_filtered_out() -> None:
    entries = [
        _rookie("SESSDATA", CROSS_SITE_VALUE, domain=".youtube.com"),
        _rookie("SESSDATA", SESSDATA_VALUE),
    ]

    assert normalize_cookies(entries) == {"SESSDATA": SESSDATA_VALUE}


def test_a_non_mapping_element_in_the_list_is_rejected_by_type_name() -> None:
    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies([_rookie("SESSDATA", SESSDATA_VALUE), "not-a-mapping"])

    assert "str" in excinfo.value.detail
    assert SESSDATA_VALUE not in excinfo.value.detail
    assert SESSDATA_VALUE not in str(excinfo.value)


def test_an_empty_cookie_list_is_rejected() -> None:
    with pytest.raises(CookieInvalidError):
        normalize_cookies([])


def test_extract_sessdata_expiry_is_none_for_a_shape_without_attributes() -> None:
    assert extract_sessdata_expiry(dict(COMPLETE_COOKIES)) is None


# ================================================== 不可识别形态


@pytest.mark.parametrize("raw", [7, 3.5, object(), True, b"\xff\xfe\x00garbage"])
def test_an_unrecognisable_shape_is_rejected(raw) -> None:
    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies(raw)

    assert excinfo.value.code.value == "cookie_invalid"


def test_an_empty_string_is_rejected() -> None:
    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies("")

    assert "空字符串" in excinfo.value.detail


def test_a_missing_path_string_is_rejected(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "cookies.txt"

    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies(str(missing))

    assert "既不是存在的文件路径" in excinfo.value.detail


def test_a_missing_path_object_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(CookieInvalidError):
        normalize_cookies(tmp_path / "nope" / "cookies.txt")


def test_a_rejection_message_never_carries_a_cookie_value() -> None:
    """正向对照：秘密确实进了被测路径（在输入里），却没有出现在任何输出上。"""
    payload = [{"name": "SESSDATA", "value": SESSDATA_VALUE}, 12345]

    with pytest.raises(CookieInvalidError) as excinfo:
        normalize_cookies(payload)

    surfaces = (str(excinfo.value), excinfo.value.detail, repr(excinfo.value))
    assert SESSDATA_VALUE in payload[0]["value"], "前提：秘密真的被喂进了这条路径"
    for surface in surfaces:
        assert SESSDATA_VALUE not in surface


# ================================================== CookieRecord 脱敏


def test_cookie_record_repr_hides_the_value_but_keeps_the_name() -> None:
    record = CookieRecord(name="SESSDATA", value=SESSDATA_VALUE, domain="bilibili.com")

    assert record.value == SESSDATA_VALUE, "前提：值真的被保存了"
    assert SESSDATA_VALUE not in repr(record)
    assert SESSDATA_VALUE not in str(record)
    assert SESSDATA_VALUE not in f"{record}"
    assert "<redacted>" in repr(record)
    assert "SESSDATA" in repr(record), "键名要留着，否则诊断价值归零"


def test_a_list_of_records_is_safe_to_log() -> None:
    """容器的 repr 走元素的 ``__repr__``，整表打日志也不能泄漏。"""
    records = parse_cookie_records(dict(COMPLETE_COOKIES))

    rendered = repr(records)
    for value in COMPLETE_COOKIES.values():
        if len(value) > 8:  # DedeUserID 是账号 ID，不是密钥
            assert value not in rendered


# ================================================== 必需键校验


@pytest.mark.parametrize("missing_key", sorted(REQUIRED_COOKIE_KEYS))
def test_saving_without_a_required_key_is_rejected(
    store: BiliCredentialStore, missing_key: str
) -> None:
    cookies = {name: value for name, value in COMPLETE_COOKIES.items() if name != missing_key}

    with pytest.raises(CookieInvalidError) as excinfo:
        store.save(cookies, source="test")

    message = str(excinfo.value) + excinfo.value.detail
    assert missing_key in message, "必须点名缺了哪个键"
    for value in cookies.values():
        assert value not in message
    assert not store.exists(), "校验失败不该留下半个凭据文件"


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_a_blank_required_value_counts_as_missing(
    store: BiliCredentialStore, blank: str
) -> None:
    cookies = dict(COMPLETE_COOKIES, SESSDATA=blank)

    with pytest.raises(CookieInvalidError) as excinfo:
        store.save(cookies, source="test")

    # ``CookieInvalidError`` 的面向用户消息是固定文案；键名只出现在 ``detail``。
    assert "SESSDATA" in excinfo.value.detail
    assert blank.strip() == ""


def test_the_required_key_set_is_exactly_the_three_upstream_needs() -> None:
    assert REQUIRED_COOKIE_KEYS == {"SESSDATA", "bili_jct", "DedeUserID"}


# ================================================== 落盘（serial）


@pytest.mark.serial
def test_save_then_load_round_trips_the_cookies(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="browser:edge", expires_at=FUTURE_EXPIRY)

    assert store.load() == COMPLETE_COOKIES
    assert store.exists()


@pytest.mark.serial
def test_save_strips_values_and_drops_unusable_entries(store: BiliCredentialStore) -> None:
    store.save(
        dict(COMPLETE_COOKIES, SESSDATA=f"  {SESSDATA_VALUE}  ", blank="   ", numeric=7),
        source="manual",
    )

    assert store.load() == COMPLETE_COOKIES


@pytest.mark.serial
def test_the_sidecar_carries_every_documented_field(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="browser:firefox", expires_at=FUTURE_EXPIRY)

    metadata = store.load_metadata()

    assert set(metadata) == {
        "dede_user_id",
        "source",
        "saved_at",
        "cookie_names",
        "cookie_count",
        "expires_at",
    }
    assert metadata["dede_user_id"] == DEDE_USER_ID_VALUE
    assert metadata["source"] == "browser:firefox"
    assert metadata["cookie_names"] == sorted(COMPLETE_COOKIES)
    assert metadata["cookie_count"] == len(COMPLETE_COOKIES)
    assert metadata["expires_at"] == FUTURE_EXPIRY
    assert metadata["saved_at"]


@pytest.mark.serial
def test_the_sidecar_text_never_contains_a_secret_value(store: BiliCredentialStore) -> None:
    """核心安全断言：metadata 段是「非敏感」的，必须真的不含密钥取值。

    B-07 把 sidecar 并进了 credential.json（一次 os.replace 才能让 cookie 与
    它的元数据不会各自为政），所以断言的对象从「另一个文件」变成「同一个文件里
    的 metadata 段」——非敏感的要求本身一字未改。
    """
    store.save(COMPLETE_COOKIES, source="browser:edge", expires_at=FUTURE_EXPIRY)

    raw = json.dumps(
        json.loads(store.credential_path.read_text(encoding="utf-8"))["metadata"],
        ensure_ascii=True,
    )

    # 正向对照：值确实被持久化过——cookies 段里有，metadata 段里没有。
    assert SESSDATA_VALUE in store.credential_path.read_text(encoding="utf-8")
    assert SESSDATA_VALUE not in raw
    assert BILI_JCT_VALUE not in raw
    assert "SESSDATA" in raw, "键名留在 cookie_names 里是设计如此"


@pytest.mark.serial
def test_an_empty_source_is_recorded_as_unknown(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="")

    assert store.load_metadata()["source"] == "unknown"


@pytest.mark.serial
def test_no_expiry_is_recorded_as_none(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="manual")

    assert store.load_metadata()["expires_at"] is None
    assert store.is_expired() is False, "没有过期信息 = 不知道过期，不能拦住投稿"


@pytest.mark.serial
def test_the_atomic_write_leaves_no_tmp_residue(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="manual", expires_at=FUTURE_EXPIRY)

    leftovers = sorted(path.name for path in store.directory.iterdir())

    # 合并布局：只剩一个文件，一次 os.replace 装上。
    assert leftovers == [CREDENTIAL_FILENAME]
    assert not list(store.directory.glob("*.tmp"))


@pytest.mark.serial
def test_the_credential_and_its_metadata_are_installed_by_one_replace(
    store: BiliCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-07：两次 os.replace 之间崩溃会留下「新 cookie + 旧 metadata」。"""
    targets: list[str] = []
    real_replace = os.replace

    def spy(source, destination):
        targets.append(str(destination))
        real_replace(source, destination)

    monkeypatch.setattr("media_sink.bili.credential.os.replace", spy)
    store.save(COMPLETE_COOKIES, source="manual", expires_at=FUTURE_EXPIRY)

    assert targets == [str(store.credential_path)]


@pytest.mark.serial
def test_the_temporary_file_name_is_unique_per_process_and_call(
    store: BiliCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """固定名的 .json.tmp 会被两个 writer 互相踩（bili_drafts 早就修了）。"""
    sources: list[str] = []
    real_replace = os.replace

    def spy(source, destination):
        sources.append(Path(source).name)
        real_replace(source, destination)

    monkeypatch.setattr("media_sink.bili.credential.os.replace", spy)
    store.save(COMPLETE_COOKIES, source="first")
    store.save(COMPLETE_COOKIES, source="second")

    assert len(set(sources)) == 2
    assert all(str(os.getpid()) in name for name in sources)


@pytest.mark.serial
def test_the_legacy_two_file_layout_is_still_read_and_then_upgraded(
    store: BiliCredentialStore,
) -> None:
    """老装机在盘上就是「扁平 credential.json + sidecar」，不能读不出来。"""
    store.directory.mkdir(parents=True, exist_ok=True)
    store.credential_path.write_text(json.dumps(COMPLETE_COOKIES), encoding="utf-8")
    store.metadata_path.write_text(
        json.dumps({"source": "legacy", "expires_at": FUTURE_EXPIRY}), encoding="utf-8"
    )

    assert store.load() == COMPLETE_COOKIES
    assert store.load_metadata()["source"] == "legacy"
    assert store.is_expired() is False

    store.save(COMPLETE_COOKIES, source="upgraded", expires_at=FUTURE_EXPIRY)

    assert store.load() == COMPLETE_COOKIES
    assert store.load_metadata()["source"] == "upgraded"
    assert not store.metadata_path.exists(), "升级后旧 sidecar 不该继续留着"


@pytest.mark.serial
def test_saving_twice_replaces_rather_than_accumulates(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="first")
    store.save(dict(COMPLETE_COOKIES, SESSDATA="second-sessdata-do-not-log"), source="second")

    assert store.load()["SESSDATA"] == "second-sessdata-do-not-log"
    assert store.load_metadata()["source"] == "second"
    assert not list(store.directory.glob("*.tmp"))


@pytest.mark.serial
def test_save_from_normalizes_and_persists_a_netscape_file(
    store: BiliCredentialStore, tmp_path: Path
) -> None:
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        _netscape_text(
            _netscape_line(".youtube.com", "SESSDATA", CROSS_SITE_VALUE),
            _netscape_line(
                ".bilibili.com", "SESSDATA", SESSDATA_VALUE, expires=str(int(FUTURE_EXPIRY))
            ),
            _netscape_line(".bilibili.com", "bili_jct", BILI_JCT_VALUE),
            _netscape_line(".bilibili.com", "DedeUserID", DEDE_USER_ID_VALUE),
        ),
        encoding="utf-8",
    )

    cookies = store.save_from(cookie_file, source="file")

    assert cookies == COMPLETE_COOKIES
    assert store.load() == COMPLETE_COOKIES
    assert store.load_metadata()["expires_at"] == FUTURE_EXPIRY
    assert CROSS_SITE_VALUE not in store.credential_path.read_text(encoding="utf-8")


@pytest.mark.serial
def test_loading_nothing_raises_credential_not_found(store: BiliCredentialStore) -> None:
    with pytest.raises(CredentialNotFoundError):
        store.load()

    assert store.exists() is False
    assert store.load_metadata() == {}


@pytest.mark.serial
def test_a_corrupt_credential_file_is_rejected_without_echoing_it(
    store: BiliCredentialStore,
) -> None:
    store.directory.mkdir(parents=True, exist_ok=True)
    store.credential_path.write_text(
        '{"SESSDATA": "' + SESSDATA_VALUE + '", oops', encoding="utf-8"
    )

    with pytest.raises(CookieInvalidError) as excinfo:
        store.load()

    surfaces = (str(excinfo.value), excinfo.value.detail, repr(excinfo.value))
    for surface in surfaces:
        assert SESSDATA_VALUE not in surface, "报错绝不能把明文 Cookie 抄进消息"


@pytest.mark.serial
def test_a_non_object_credential_file_is_rejected(store: BiliCredentialStore) -> None:
    store.directory.mkdir(parents=True, exist_ok=True)
    store.credential_path.write_text('["SESSDATA"]', encoding="utf-8")

    with pytest.raises(CookieInvalidError) as excinfo:
        store.load()

    assert "list" in excinfo.value.detail


@pytest.mark.serial
def test_a_credential_file_missing_a_required_key_is_rejected(
    store: BiliCredentialStore,
) -> None:
    store.directory.mkdir(parents=True, exist_ok=True)
    store.credential_path.write_text(
        json.dumps({"SESSDATA": SESSDATA_VALUE}), encoding="utf-8"
    )

    with pytest.raises(CookieInvalidError) as excinfo:
        store.load()

    message = str(excinfo.value) + excinfo.value.detail
    assert "bili_jct" in message and "DedeUserID" in message
    assert SESSDATA_VALUE not in message


@pytest.mark.serial
def test_an_expired_sidecar_makes_ensure_usable_raise(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="manual", expires_at=time.time() - 60)

    assert store.is_expired() is True
    assert store.load() == COMPLETE_COOKIES, "load() 本身不判过期"
    with pytest.raises(CookieExpiredError) as excinfo:
        store.ensure_usable()

    assert excinfo.value.code.value == "cookie_expired"
    for value in COMPLETE_COOKIES.values():
        assert value not in str(excinfo.value) + excinfo.value.detail


@pytest.mark.serial
def test_a_live_sidecar_lets_ensure_usable_through(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="manual", expires_at=FUTURE_EXPIRY)

    assert store.ensure_usable() == COMPLETE_COOKIES


@pytest.mark.serial
def test_an_unparsable_sidecar_expiry_is_treated_as_unknown(
    store: BiliCredentialStore,
) -> None:
    store.save(COMPLETE_COOKIES, source="manual", expires_at=FUTURE_EXPIRY)
    store.metadata_path.write_text(json.dumps({"expires_at": "soon"}), encoding="utf-8")

    assert store.is_expired() is False


@pytest.mark.serial
def test_clear_removes_both_files_and_is_idempotent(store: BiliCredentialStore) -> None:
    store.save(COMPLETE_COOKIES, source="manual")
    assert store.exists()

    store.clear()

    assert not store.exists()
    assert not store.credential_path.exists()
    assert not store.metadata_path.exists()
    assert store.load_metadata() == {}

    store.clear()  # 第二次不得抛异常
    assert not store.exists()


@pytest.mark.serial
def test_clear_on_an_untouched_directory_does_not_raise(tmp_path: Path) -> None:
    BiliCredentialStore(tmp_path / "never-created").clear()


@pytest.mark.serial
def test_the_store_repr_names_the_directory_but_no_secret(
    store: BiliCredentialStore,
) -> None:
    store.save(COMPLETE_COOKIES, source="manual")

    rendered = repr(store)

    # 正向对照：这个 store 手上确实握着秘密（磁盘上就是它写的）。
    assert SESSDATA_VALUE in store.credential_path.read_text(encoding="utf-8")
    assert SESSDATA_VALUE not in rendered
    assert BILI_JCT_VALUE not in rendered
    # ``!r`` 会把 Windows 路径里的反斜杠转义，比对目录名而不是整条原始路径。
    assert store.directory.name in rendered
    assert rendered.startswith("BiliCredentialStore(directory=")


@pytest.mark.serial
def test_the_save_log_line_carries_key_names_only(
    store: BiliCredentialStore, caplog
) -> None:
    with caplog.at_level("INFO", logger="media_sink.bili.credential"):
        store.save(COMPLETE_COOKIES, source="browser:edge", expires_at=FUTURE_EXPIRY)

    text = caplog.text
    assert "browser:edge" in text, "前提：这条日志真的产生了"
    assert "SESSDATA" in text, "键名是有诊断价值的部分"
    assert SESSDATA_VALUE not in text
    assert BILI_JCT_VALUE not in text


@pytest.mark.serial
def test_the_default_directory_lives_under_local_data() -> None:
    """N-13：默认目录只做只读断言——绝不在测试里对它 save()。

    凭据不再落在项目根的第三个落盘根 ``state/`` 下：那里的明文 Cookie 删掉
    ``local_data/`` 也清不掉，与「本机数据只有两个根」的约束直接冲突。
    """
    default_store = BiliCredentialStore()

    # 产品代码从 local_data_paths 解析路径，因此测试夹具的重定向对它生效，
    # 默认构造也不会碰到开发者自己的那一份。
    assert default_store.directory == Path(local_data_paths.BILI_UPLOAD_STATE_DIR)
    assert default_store.credential_path.name == CREDENTIAL_FILENAME
    assert default_store.metadata_path.name == METADATA_FILENAME

    # 真实布局（未被夹具重定向的那两个常量）落在 local_data/ 之下。
    assert DEFAULT_CREDENTIAL_SUBDIR == ("local_data", "bili_upload")
    assert (
        local_data_paths.PROJECT_ROOT.joinpath(*DEFAULT_CREDENTIAL_SUBDIR)
        == local_data_paths.LOCAL_DATA_DIR / "bili_upload"
    )


# ================================================== 账号标识（N-01 的凭据层）


@pytest.mark.serial
def test_account_identity_is_stable_for_one_saved_credential(
    store: BiliCredentialStore,
) -> None:
    store.save(COMPLETE_COOKIES, source="test")

    identity = store.account_identity()

    assert identity == store.account_identity(), "同一份凭据必须给出同一个标识"
    assert DEDE_USER_ID_VALUE in identity, "账号 ID 是非敏感的，正是要用来区分账号"


@pytest.mark.serial
def test_account_identity_never_contains_a_cookie_value(
    store: BiliCredentialStore,
) -> None:
    """标识会被放进队列任务、写进日志，因此不能带任何密钥。"""
    store.save(COMPLETE_COOKIES, source="test")

    identity = store.account_identity()

    assert SESSDATA_VALUE not in identity
    assert BILI_JCT_VALUE not in identity


@pytest.mark.serial
def test_account_identity_changes_when_another_account_is_imported(
    store: BiliCredentialStore,
) -> None:
    store.save(COMPLETE_COOKIES, source="test")
    first = store.account_identity()

    store.save({**COMPLETE_COOKIES, "DedeUserID": "87654321"}, source="test")

    assert store.account_identity() != first


@pytest.mark.serial
def test_account_identity_changes_when_the_same_account_is_reimported(
    store: BiliCredentialStore,
) -> None:
    """同一个号重新导入也算换代：旧的登录态可能已经被这次导入作废。"""
    store.save(COMPLETE_COOKIES, source="test")
    first = store.account_identity()
    time.sleep(0.01)

    store.save(COMPLETE_COOKIES, source="test")

    assert store.account_identity() != first


@pytest.mark.serial
def test_account_identity_is_empty_without_a_credential(
    store: BiliCredentialStore,
) -> None:
    assert store.account_identity() == ""


@pytest.mark.serial
def test_account_identity_reads_a_legacy_flat_credential(
    store: BiliCredentialStore,
) -> None:
    """合并布局之前的扁平 credential.json 里也有 DedeUserID，仍应给出标识。"""
    store.directory.mkdir(parents=True, exist_ok=True)
    store.credential_path.write_text(
        json.dumps(COMPLETE_COOKIES), encoding="utf-8"
    )

    identity = store.account_identity()

    assert DEDE_USER_ID_VALUE in identity
    assert SESSDATA_VALUE not in identity
