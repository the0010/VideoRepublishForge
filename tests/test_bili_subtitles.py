"""B 站 CC 字幕（bcc）上传的离线测试。

全部用例都在默认 lane（`not network and not serial`）：没有任何真实网络请求，
`FakeClient` 只记录 `request_json` 收到的参数并回放预置响应。

本模块最有价值的断言有两组：

1. **`lan` 白名单**。该接口只认裸 ISO 639-1 代码，`zh-CN` / `en-US` 这类 BCP-47
   形式会被服务端以 `79011 不合法的语言` 拒绝。这是实测结论（2026-08-22，稿件号已替换为示例，
   BV1xx00000xx），也是唯一一处公开参考资料（FXTD-ODYSSEY）写错了的地方，
   所以这里既测拦截也测报错文案里给出的替代代码。
2. **请求形状**。`draft/save` 是 form 编码而非 json，`oid` 必须是 cid 而不是 aid
   （传 aid 会被接受然后把字幕挂到不存在的地方），`sign` / `submit` 是字符串而非
   bool。这几点都不是从接口名能猜出来的。
"""

from __future__ import annotations

from typing import Any

import pytest

from media_sink.bili.subtitles import (
    DEFAULT_STYLE,
    MAX_BCC_BYTES,
    REJECTED_LANGUAGE_HINTS,
    SUBTITLE_DRAFT_SAVE_URL,
    VERIFIED_LANGUAGES,
    VIDEO_VIEW_URL,
    SubtitleCue,
    cues_to_bcc,
    get_archive_pages,
    parse_srt,
    srt_to_bcc,
    upload_subtitle,
    wait_for_cid,
)
from media_sink.errors import (
    BiliUploadError,
    CancelledError,
    MetaInvalidError,
    UploadFailedError,
)

CSRF = "test-bili-jct"
CID = 10000000001
AID = 100000000000001
BVID = "BV1xx00000xx"


class FakeClient:
    """打桩 client：只暴露 subtitles.py 用到的三个公开面。"""

    def __init__(self, responses: Any = None, *, csrf: str = CSRF,
                 logged_in: bool = True) -> None:
        if responses is None:
            responses = []
        elif isinstance(responses, dict):
            responses = [responses]
        self._responses = list(responses)
        self._csrf = csrf
        self._logged_in = logged_in
        self.calls: list[dict[str, Any]] = []

    @property
    def csrf(self) -> str:
        return self._csrf

    @property
    def is_logged_in(self) -> bool:
        return self._logged_in

    def request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self._responses:
            raise AssertionError("FakeClient 收到了预期之外的请求")
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def _ok(data: Any = None) -> dict[str, Any]:
    return {"code": 0, "message": "0", "data": data}


def _bcc(*contents: str) -> dict[str, Any]:
    return cues_to_bcc([SubtitleCue(float(i), i + 1.0, c) for i, c in enumerate(contents)])


SAMPLE_SRT = """1
00:00:01,170 --> 00:00:07,810
 My friend Steppy wants to troll me for a video

2
00:00:07,810 --> 00:00:12,750
second line
continues here
"""


# --------------------------------------------------------------------------- #
# srt 解析
# --------------------------------------------------------------------------- #
def test_parse_srt_basic_shape() -> None:
    cues = parse_srt(SAMPLE_SRT)
    assert len(cues) == 2
    assert cues[0].start == pytest.approx(1.17)
    assert cues[0].end == pytest.approx(7.81)
    assert cues[0].content == "My friend Steppy wants to troll me for a video"
    # 多行 cue 用 \n 连接，不是拼成一行
    assert cues[1].content == "second line\ncontinues here"


def test_parse_srt_tolerates_bom_crlf_and_dot_separator() -> None:
    text = "﻿1\r\n00:00:01.500 --> 00:00:02.500\r\nhello\r\n\r\n"
    cues = parse_srt(text)
    assert len(cues) == 1
    assert cues[0].start == pytest.approx(1.5)
    assert cues[0].content == "hello"


def test_parse_srt_short_millis_is_a_fraction_not_a_count() -> None:
    """`.5` 是 500ms，不是 5ms —— 按位数缩放而不是当整数毫秒。"""
    cues = parse_srt("1\n00:00:01.5 --> 00:00:02.25\nx\n")
    assert cues[0].start == pytest.approx(1.5)
    assert cues[0].end == pytest.approx(2.25)


def test_parse_srt_strips_markup_and_drops_empty_cues() -> None:
    text = (
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}<i>italic</i>\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n<b></b>\n\n"
    )
    cues = parse_srt(text)
    assert len(cues) == 1, "只剩标记、去掉后为空的 cue 应当被丢弃"
    assert cues[0].content == "italic"


def test_parse_srt_skips_reversed_timings() -> None:
    cues = parse_srt("1\n00:00:05,000 --> 00:00:02,000\nbackwards\n")
    assert cues == ()


def test_parse_srt_survives_missing_index_line() -> None:
    cues = parse_srt("00:00:01,000 --> 00:00:02,000\nno index above\n")
    assert len(cues) == 1


# --------------------------------------------------------------------------- #
# bcc 生成
# --------------------------------------------------------------------------- #
def test_cues_to_bcc_uses_seconds_and_carries_style() -> None:
    bcc = srt_to_bcc(SAMPLE_SRT)
    assert bcc["body"][0]["from"] == pytest.approx(1.17)
    assert bcc["body"][0]["to"] == pytest.approx(7.81)
    assert bcc["body"][0]["location"] == 2
    for key, value in DEFAULT_STYLE.items():
        assert bcc[key] == value


def test_cues_to_bcc_style_override_is_per_key() -> None:
    bcc = cues_to_bcc([SubtitleCue(0.0, 1.0, "x")], style={"font_size": 0.6})
    assert bcc["font_size"] == 0.6
    assert bcc["font_color"] == DEFAULT_STYLE["font_color"]


def test_srt_to_bcc_rejects_a_file_with_no_cues() -> None:
    with pytest.raises(MetaInvalidError):
        srt_to_bcc("这不是字幕文件")


# --------------------------------------------------------------------------- #
# lan 白名单：本模块最重要的一组断言
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("lan", sorted(VERIFIED_LANGUAGES))
def test_verified_languages_reach_the_network(lan: str) -> None:
    client = FakeClient(_ok())
    upload_subtitle(client, cid=CID, lan=lan, bcc=_bcc("x"), aid=AID)
    assert len(client.calls) == 1


@pytest.mark.parametrize("bad,expected", sorted(REJECTED_LANGUAGE_HINTS.items()))
def test_bcp47_codes_are_blocked_locally_with_a_suggestion(bad: str, expected: str) -> None:
    """`zh-CN` 这类写法必须在发请求之前就失败，并指出正确代码。"""
    client = FakeClient()
    with pytest.raises(MetaInvalidError) as excinfo:
        upload_subtitle(client, cid=CID, lan=bad, bcc=_bcc("x"), aid=AID)
    assert repr(expected) in excinfo.value.detail
    assert client.calls == [], "被拦截的语言代码不应该发出任何请求"


def test_unknown_lan_can_be_forced() -> None:
    client = FakeClient(_ok())
    upload_subtitle(
        client, cid=CID, lan="xx-YY", bcc=_bcc("x"), aid=AID, allow_unknown_lan=True
    )
    assert client.calls[0]["data"]["lan"] == "xx-YY"


def test_simplified_chinese_is_bare_zh() -> None:
    """回归钉：`zh-Hans` 看着对，服务端不认；简体就是裸 `zh`。"""
    assert "zh" in VERIFIED_LANGUAGES
    assert "zh-Hans" not in VERIFIED_LANGUAGES
    assert REJECTED_LANGUAGE_HINTS["zh-Hans"] == "zh"


# --------------------------------------------------------------------------- #
# 请求形状
# --------------------------------------------------------------------------- #
def test_draft_save_request_shape() -> None:
    client = FakeClient(_ok())
    upload_subtitle(client, cid=CID, lan="zh", bcc=_bcc("你好"), aid=AID, bvid=BVID)
    call = client.calls[0]
    assert call["method"] == "post"
    assert call["url"] == SUBTITLE_DRAFT_SAVE_URL
    assert "json" not in call, "该接口是 form 编码，不是 json"
    form = call["data"]
    assert form["oid"] == CID, "oid 必须是 cid，传 aid 会静默挂到不存在的地方"
    assert form["oid"] != AID
    assert form["aid"] == AID and form["bvid"] == BVID
    assert form["type"] == 1
    assert form["sign"] == "false" and form["submit"] == "true"
    assert form["csrf"] == CSRF
    assert "你好" in form["data"], "bcc 以非转义 UTF-8 发送"


def test_submit_false_sends_a_draft() -> None:
    client = FakeClient(_ok())
    upload_subtitle(client, cid=CID, lan="zh", bcc=_bcc("x"), aid=AID, submit=False)
    assert client.calls[0]["data"]["submit"] == "false"


# --------------------------------------------------------------------------- #
# 前置校验
# --------------------------------------------------------------------------- #
def test_upload_requires_login() -> None:
    client = FakeClient(_ok(), logged_in=False)
    with pytest.raises(UploadFailedError):
        upload_subtitle(client, cid=CID, lan="zh", bcc=_bcc("x"), aid=AID)
    assert client.calls == []


def test_upload_requires_a_cid() -> None:
    client = FakeClient(_ok())
    with pytest.raises(MetaInvalidError):
        upload_subtitle(client, cid=0, lan="zh", bcc=_bcc("x"), aid=AID)
    assert client.calls == []


def test_upload_requires_aid_or_bvid() -> None:
    client = FakeClient(_ok())
    with pytest.raises(MetaInvalidError):
        upload_subtitle(client, cid=CID, lan="zh", bcc=_bcc("x"))
    assert client.calls == []


def test_oversized_bcc_fails_before_the_request() -> None:
    client = FakeClient(_ok())
    huge = cues_to_bcc([SubtitleCue(float(i), i + 1.0, "х" * 200) for i in range(20000)])
    with pytest.raises(MetaInvalidError) as excinfo:
        upload_subtitle(client, cid=CID, lan="zh", bcc=huge, aid=AID)
    assert str(MAX_BCC_BYTES) in excinfo.value.detail
    assert client.calls == []


def test_server_rejection_is_classified_and_keeps_the_server_message() -> None:
    """79011 的原文必须留在 detail 里——只渲染 str(error) 会把原因丢光。"""
    client = FakeClient({"code": 79011, "message": "不合法的语言"})
    with pytest.raises(BiliUploadError) as excinfo:
        upload_subtitle(
            client, cid=CID, lan="xx", bcc=_bcc("x"), aid=AID, allow_unknown_lan=True
        )
    assert "79011" in excinfo.value.detail
    assert "不合法的语言" in excinfo.value.detail


# --------------------------------------------------------------------------- #
# cid 发现
# --------------------------------------------------------------------------- #
def test_get_archive_pages_reads_the_public_view() -> None:
    client = FakeClient(_ok({"pages": [{"cid": CID}, {"cid": 2}]}))
    pages = get_archive_pages(client, bvid=BVID)
    assert [p["cid"] for p in pages] == [CID, 2]
    assert client.calls[0]["url"] == VIDEO_VIEW_URL
    assert client.calls[0]["params"] == {"bvid": BVID}


def test_get_archive_pages_prefers_bvid_when_both_given() -> None:
    """回归钉：新稿件的 15 位 aid 会让该接口返回别的视频，bvid 才可靠。"""
    client = FakeClient(_ok({"pages": [{"cid": CID}]}))
    get_archive_pages(client, aid=AID, bvid=BVID)
    assert client.calls[0]["params"] == {"bvid": BVID}


def test_get_archive_pages_falls_back_to_aid() -> None:
    client = FakeClient(_ok({"pages": [{"cid": CID}]}))
    get_archive_pages(client, aid=AID)
    assert client.calls[0]["params"] == {"aid": AID}


@pytest.mark.parametrize(
    "response",
    [
        {"code": -404, "message": "啥都木有"},  # 转码中，稿件还不可读
        {"code": 0, "data": {"pages": []}},
        {"code": 0, "data": None},
    ],
)
def test_transcoding_states_report_not_ready_instead_of_raising(response: dict) -> None:
    assert get_archive_pages(FakeClient(response), bvid=BVID) == ()


def test_a_page_without_a_cid_is_still_returned_by_get_archive_pages() -> None:
    """N-08：视图有几个分P就返回几个，就绪与否由 ``wait_for_cid`` 判定。

    过去这里把没有 cid 的分P直接滤掉，于是「多分P、只有前几个转码完」和
    「本来就只有这么多分P」在调用方眼里完全一样，字幕就贴到了子集上。
    """
    client = FakeClient(_ok({"pages": [{"cid": CID}, {"cid": 0}, {"page": 3}]}))
    assert len(get_archive_pages(client, bvid=BVID)) == 3


def test_wait_for_cid_polls_until_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr("media_sink.bili.subtitles.time.sleep", slept.append)
    client = FakeClient(
        [
            {"code": -404, "message": "啥都木有"},
            {"code": 0, "data": {"pages": []}},
            _ok({"pages": [{"cid": CID}]}),
            _ok({"pages": [{"cid": CID}]}),
        ]
    )
    pages = wait_for_cid(client, bvid=BVID, poll_interval_seconds=30)
    assert [p["cid"] for p in pages] == [CID]
    assert slept == [30, 30, 30], "每次未就绪、以及首次就绪之后的确认轮，都要等待"


def test_wait_for_cid_refuses_a_single_unconfirmed_snapshot() -> None:
    """N-08：第一次非空结果可能是转码期的临时 cid，随后会被换掉。

    docstring 一直声称「never short-circuits」，实现却在 ``if pages:`` 就返回；
    字幕于是贴到一个马上失效的 id 上，失败得毫无声息。
    """
    client = FakeClient(
        [
            _ok({"pages": [{"cid": 111}]}),
            _ok({"pages": [{"cid": 222}]}),
            _ok({"pages": [{"cid": 222}]}),
        ]
    )

    pages = wait_for_cid(client, bvid=BVID, poll_interval_seconds=0)

    assert [p["cid"] for p in pages] == [222]
    assert len(client.calls) == 3, "临时 cid 与稳定 cid 至少要各看一次"


def test_wait_for_cid_waits_for_every_part_of_a_multi_part_archive() -> None:
    """N-08：一个分P还没有 cid，整份快照就不算就绪，不能只贴已就绪的分P。"""
    client = FakeClient(
        [
            _ok({"pages": [{"cid": 111}, {"cid": 0}]}),
            _ok({"pages": [{"cid": 111}, {"cid": 222}]}),
            _ok({"pages": [{"cid": 111}, {"cid": 222}]}),
        ]
    )

    pages = wait_for_cid(client, bvid=BVID, poll_interval_seconds=0)

    assert [p["cid"] for p in pages] == [111, 222]


def test_wait_for_cid_restarts_stability_when_a_part_regresses() -> None:
    """就绪 -> 未就绪 -> 就绪：连续性被打断，必须重新数两次一致。"""
    client = FakeClient(
        [
            _ok({"pages": [{"cid": 111}]}),
            {"code": -404, "message": "啥都木有"},
            _ok({"pages": [{"cid": 111}]}),
            _ok({"pages": [{"cid": 111}]}),
        ]
    )

    pages = wait_for_cid(client, bvid=BVID, poll_interval_seconds=0)

    assert [p["cid"] for p in pages] == [111]
    assert len(client.calls) == 4


def test_wait_for_cid_cancels_inside_the_wait_not_after_it() -> None:
    """B-06：轮询间隔曾经是不可中断的 time.sleep，取消最长要等 20 秒。"""
    import threading
    import time as real_time

    cancel_event = threading.Event()
    client = FakeClient([{"code": -404, "message": "啥都木有"}] * 5)
    threading.Timer(0.02, cancel_event.set).start()

    started = real_time.monotonic()
    with pytest.raises(CancelledError):
        wait_for_cid(
            client, bvid=BVID, poll_interval_seconds=30, cancel_event=cancel_event
        )
    assert real_time.monotonic() - started < 5, "取消必须打断等待本身"


def test_wait_for_cid_without_a_cancel_event_still_sleeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新增形参不改变旧调用方的行为（on_wait 回调路径保持原样）。"""
    slept: list[float] = []
    monkeypatch.setattr("media_sink.bili.subtitles.time.sleep", slept.append)
    attempts: list[int] = []
    client = FakeClient(
        [
            {"code": -404},
            _ok({"pages": [{"cid": CID}]}),
            _ok({"pages": [{"cid": CID}]}),
        ]
    )

    wait_for_cid(client, bvid=BVID, poll_interval_seconds=7, on_wait=attempts.append)

    assert slept == [7, 7] and attempts == [1, 2]


def test_wait_for_cid_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("media_sink.bili.subtitles.time.sleep", lambda _s: None)
    clock = iter([0.0] + [1000.0] * 10)
    monkeypatch.setattr("media_sink.bili.subtitles.time.monotonic", lambda: next(clock))
    client = FakeClient([{"code": -404, "message": "啥都木有"}] * 5)
    with pytest.raises(UploadFailedError) as excinfo:
        wait_for_cid(client, bvid=BVID, timeout_seconds=60, poll_interval_seconds=1)
    assert "字幕可以稍后单独补传" in str(excinfo.value) or "补传" in excinfo.value.detail
