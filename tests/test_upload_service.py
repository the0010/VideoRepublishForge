"""``UploadService`` 编排层的默认 lane 用例。

所有外部协作者均通过公开构造参数注入；视频使用 ``tmp_path`` 中的真实小文件，
不访问网络、不启动子进程、不创建 Qt 对象，也不写项目 ``state/``。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import requests

from media_sink import (
    PHASE_DONE,
    PHASE_MERGE,
    PHASE_UPLOAD,
    UPLOAD_PHASES,
    AccountChangedError,
    ArchiveMeta,
    BiliUploadError,
    CancelledError,
    CookieExpiredError,
    CookieInvalidError,
    CoverFailedError,
    CredentialNotFoundError,
    MetaInvalidError,
    NetworkError,
    SubmitAmbiguousError,
    ToolNotFoundError,
    UploadFailedError,
    SubtitleTrack,
    UploadProgress,
    UploadResume,
    UploadSelection,
    UploadService,
    VideoNotFoundError,
    VideoUnreadableError,
)
from media_sink import upload_service


FAKE_SESSDATA = "fake-sessdata-do-not-log"
FAKE_COOKIES = {"SESSDATA": FAKE_SESSDATA, "bili_jct": "fake-csrf-do-not-log"}
UPLOADED_PART = {"title": "part-one", "filename": "uploaded-token", "desc": ""}
_MISSING = object()


def _meta(**overrides: Any) -> ArchiveMeta:
    base = dict(
        title="示例标题",
        tid=122,
        tags=("标签一",),
        copyright=2,
        source="https://example.test/source",
    )
    base.update(overrides)
    return ArchiveMeta(**base)


def _video(tmp_path: Path, name: str = "video.mp4") -> Path:
    path = tmp_path / name
    path.write_bytes(b"fake-video-bytes")
    return path


class FakeCredentialStore:
    def __init__(
        self,
        events: list[str],
        error: BiliUploadError | None = None,
        identity: str = "",
    ) -> None:
        self.events = events
        self.error = error
        #: 非敏感的「哪个账号 + 第几次导入」指纹，可以随时被改写来模拟换号。
        self.identity = identity

    def ensure_usable(self) -> dict[str, str]:
        self.events.append("credentials")
        if self.error is not None:
            raise self.error
        return dict(FAKE_COOKIES)

    def account_identity(self) -> str:
        self.events.append("account_identity")
        return self.identity


class FakeClient:
    def __init__(self, events: list[str], **actions: Any) -> None:
        self.events = events
        self.actions = actions
        self.close_calls = 0
        self.login_cookies: dict[str, str] | None = None
        self.upload_calls: list[dict[str, Any]] = []
        self.cover_bytes: list[bytes] = []
        self.submitted_payloads: list[dict[str, Any]] = []

    @staticmethod
    def _resolve(action: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(action, BaseException):
            raise action
        if callable(action):
            return action(*args, **kwargs)
        return action

    def login_by_cookies(self, cookies: dict[str, str]) -> dict[str, Any]:
        self.events.append("login")
        self.login_cookies = dict(cookies)
        action = self.actions.get("login_by_cookies", _MISSING)
        if action is not _MISSING:
            return self._resolve(action, cookies)
        return {"code": 0}

    def upload_file(
        self,
        filepath: str,
        lines: str = "AUTO",
        tasks: int = 3,
        *,
        on_progress=None,
        cancel_event=None,
    ) -> dict[str, Any]:
        self.events.append("upload")
        self.upload_calls.append(
            {
                "filepath": filepath,
                "lines": lines,
                "tasks": tasks,
                "on_progress": on_progress,
                "cancel_event": cancel_event,
            }
        )
        action = self.actions.get("upload_file", _MISSING)
        if action is not _MISSING:
            return self._resolve(
                action,
                filepath,
                lines=lines,
                tasks=tasks,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        if on_progress is not None:
            filename = Path(filepath).name
            on_progress(UploadProgress(phase=PHASE_UPLOAD, percent=50.0, filename=filename))
            on_progress(UploadProgress(phase=PHASE_MERGE, percent=100.0, filename=filename))
        return dict(UPLOADED_PART)

    def cover_up(self, image_bytes: bytes) -> str:
        self.events.append("cover_up")
        self.cover_bytes.append(image_bytes)
        action = self.actions.get("cover_up", _MISSING)
        if action is not _MISSING:
            return self._resolve(action, image_bytes)
        return "https://image.example.test/cover.jpg"

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.events.append("submit")
        self.submitted_payloads.append(payload)
        action = self.actions.get("submit", _MISSING)
        if action is not _MISSING:
            return self._resolve(action, payload)
        return {"code": 0, "data": {"bvid": "BV1fake", "aid": 24680}}

    def myinfo(self) -> dict[str, Any]:
        self.events.append("myinfo")
        action = self.actions.get("myinfo", _MISSING)
        if action is not _MISSING:
            return self._resolve(action)
        return {"code": 0, "data": {"mid": 123, "name": "测试用户", "level": 6}}

    def close(self) -> None:
        self.events.append("close")
        self.close_calls += 1


def _service(
    client: FakeClient,
    events: list[str],
    *,
    credential_error: BiliUploadError | None = None,
    cover_builder: Any = _MISSING,
    account_identity: str = "",
) -> UploadService:
    store = FakeCredentialStore(events, credential_error, account_identity)

    def client_factory() -> FakeClient:
        events.append("factory")
        return client

    if cover_builder is _MISSING:

        def cover_builder(cover_path: str) -> bytes:
            events.append("cover_builder")
            return b"fake-jpeg-bytes"

    return UploadService(
        credential_store=store,
        client_factory=client_factory,
        cover_builder=cover_builder,
    )


def _assert_no_network_step(events: list[str]) -> None:
    assert "login" not in events
    assert "upload" not in events
    assert "cover_up" not in events
    assert "submit" not in events


# ---------------------------------------------------------------- happy path


def test_upload_runs_the_complete_pipeline_and_submits_a_list_of_video_dicts(
    tmp_path, monkeypatch
) -> None:
    """登录先于上传、提交是最后一步，且 part 必须包成 ``list[dict]``。

    少掉外层列表会生成空视频稿件，因此这里直接观察传入
    ``build_submit_payload`` 的参数，而不只观察最终返回值。
    """
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    video = _video(tmp_path)
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"fake-cover-source")
    captured: dict[str, Any] = {}
    real_builder = upload_service.build_submit_payload

    def capture_payload(meta, *, videos, cover_url):
        captured["videos"] = videos
        captured["cover_url"] = cover_url
        return real_builder(meta, videos=videos, cover_url=cover_url)

    monkeypatch.setattr(upload_service, "build_submit_payload", capture_payload)

    result = service.upload(
        _meta(cover_path=str(cover)),
        UploadSelection(video_path=str(video)),
    )

    assert result.success
    assert result.bvid == "BV1fake"
    assert result.aid == 24680
    assert type(captured["videos"]) is list
    assert captured["videos"] == [UPLOADED_PART]
    assert type(captured["videos"][0]) is dict
    assert client.submitted_payloads[0]["videos"] == [UPLOADED_PART]
    assert events == [
        "factory",
        "credentials",
        "login",
        "upload",
        "cover_builder",
        "cover_up",
        "submit",
        "close",
    ]
    assert client.close_calls == 1


def test_an_original_archive_without_a_source_reaches_submit(tmp_path) -> None:
    """反向护栏：来源为空只拒绝转载稿，合法自制稿必须完整通过。"""
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)

    result = service.upload(
        _meta(copyright=1, source="", cover_path=""),
        UploadSelection(video_path=str(_video(tmp_path))),
    )

    assert result.success
    assert events[-2:] == ["submit", "close"]


# ------------------------------------------------ validation and preflight


def test_a_reprint_without_a_source_fails_before_client_creation(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)

    with pytest.raises(MetaInvalidError) as excinfo:
        service.upload(
            _meta(copyright=2, source="   "),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert str(excinfo.value) == "稿件信息有误，请修改后重试。"
    assert "转载来源" in excinfo.value.detail
    assert events == []
    assert client.close_calls == 0


def test_a_missing_video_fails_before_client_creation(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    missing = tmp_path / "missing.mp4"

    with pytest.raises(VideoNotFoundError) as excinfo:
        service.upload(_meta(), UploadSelection(video_path=str(missing)))

    assert str(excinfo.value) == "待投稿的视频文件不存在。"
    assert str(missing) in excinfo.value.detail
    assert events == []


def test_an_empty_video_fails_before_client_creation(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")

    with pytest.raises(VideoUnreadableError) as excinfo:
        service.upload(_meta(), UploadSelection(video_path=str(empty)))

    assert str(excinfo.value) == "无法读取视频文件，请检查文件是否被占用或权限是否足够。"
    assert "文件为空" in excinfo.value.detail
    assert events == []


def test_an_unreadable_video_fails_before_client_creation(tmp_path, monkeypatch) -> None:
    """Windows 的 chmod 不可靠，定点模拟 ACL 拒绝，同时保留真实非空文件。"""
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    video = _video(tmp_path)
    real_open = Path.open

    def denied_open(path: Path, *args: Any, **kwargs: Any):
        if path == video:
            raise PermissionError("access denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied_open)

    with pytest.raises(VideoUnreadableError) as excinfo:
        service.upload(_meta(), UploadSelection(video_path=str(video)))

    assert "PermissionError" in excinfo.value.detail
    assert str(video) in excinfo.value.detail
    assert "PermissionError" not in str(excinfo.value)
    assert events == []


def test_a_readable_nonempty_video_reaches_the_upload_step(tmp_path) -> None:
    """反向护栏：文件前置检查不能把正常的小文件也判为不可读。"""
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    video = _video(tmp_path)

    result = service.upload(_meta(), UploadSelection(video_path=str(video)))

    assert result.success
    assert client.upload_calls[0]["filepath"] == str(video)


@pytest.mark.parametrize(
    "error_type",
    [CredentialNotFoundError, CookieExpiredError, CookieInvalidError],
    ids=["missing", "expired", "invalid"],
)
def test_credential_errors_pass_through_unchanged_before_login(tmp_path, error_type) -> None:
    expected = error_type("credential diagnostic")
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events, credential_error=expected)

    with pytest.raises(error_type) as excinfo:
        service.upload(_meta(), UploadSelection(video_path=str(_video(tmp_path))))

    assert excinfo.value is expected
    assert excinfo.value.detail == "credential diagnostic"
    _assert_no_network_step(events)
    assert events == ["factory", "credentials", "close"]
    assert client.close_calls == 1


# ------------------------------------------------------------- cancellation


def test_a_pre_cancelled_upload_never_creates_a_client(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(CancelledError):
        service.upload(
            _meta(),
            UploadSelection(video_path=str(_video(tmp_path))),
            cancel_event=cancel_event,
        )

    assert events == []
    assert client.close_calls == 0


def test_cancellation_set_during_upload_raises_and_closes_the_client(tmp_path) -> None:
    events: list[str] = []
    cancel_event = threading.Event()

    def cancel_during_upload(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        cancel_event.set()
        return dict(UPLOADED_PART)

    client = FakeClient(events, upload_file=cancel_during_upload)
    service = _service(client, events)

    with pytest.raises(CancelledError):
        service.upload(
            _meta(),
            UploadSelection(video_path=str(_video(tmp_path))),
            cancel_event=cancel_event,
        )

    assert "submit" not in events
    assert events[-1] == "close"
    assert client.close_calls == 1


# --------------------------------------------------------------------- cover


def test_an_empty_cover_path_skips_cover_work_and_still_submits(tmp_path) -> None:
    events: list[str] = []

    def forbidden_builder(_cover_path: str) -> bytes:
        raise AssertionError("空封面路径不该调用 cover_builder")

    client = FakeClient(events)
    service = _service(client, events, cover_builder=forbidden_builder)

    result = service.upload(
        _meta(cover_path="   "),
        UploadSelection(video_path=str(_video(tmp_path))),
    )

    assert result.success
    assert "cover_up" not in events
    assert client.submitted_payloads[0]["cover"] == ""


def test_cover_build_failure_is_fail_fast_and_prevents_submit(tmp_path) -> None:
    events: list[str] = []

    def failing_builder(_cover_path: str) -> bytes:
        events.append("cover_builder")
        raise ValueError("decoder exploded")

    client = FakeClient(events)
    service = _service(client, events, cover_builder=failing_builder)

    with pytest.raises(CoverFailedError) as excinfo:
        service.upload(
            _meta(cover_path=str(tmp_path / "cover.png")),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert str(excinfo.value) == "封面上传失败，可更换封面图片后重试。"
    assert "封面处理失败：ValueError: decoder exploded" in excinfo.value.detail
    assert "submit" not in events
    assert client.close_calls == 1


def test_cover_upload_failure_is_fail_fast_and_prevents_submit(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events, cover_up=RuntimeError("cover endpoint exploded"))
    service = _service(client, events)

    with pytest.raises(CoverFailedError) as excinfo:
        service.upload(
            _meta(cover_path=str(tmp_path / "cover.png")),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert "封面上传失败：RuntimeError: cover endpoint exploded" in excinfo.value.detail
    assert "submit" not in events
    assert client.close_calls == 1


def test_tool_not_found_from_cover_builder_passes_through_unchanged(tmp_path) -> None:
    expected = ToolNotFoundError("ffmpeg", "missing injected ffmpeg")
    events: list[str] = []

    def missing_tool(_cover_path: str) -> bytes:
        raise expected

    client = FakeClient(events)
    service = _service(client, events, cover_builder=missing_tool)

    with pytest.raises(ToolNotFoundError) as excinfo:
        service.upload(
            _meta(cover_path=str(tmp_path / "cover.png")),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert excinfo.value is expected
    assert not isinstance(excinfo.value, CoverFailedError)
    assert "submit" not in events
    assert client.close_calls == 1


# ------------------------------------------------------------------ progress


def test_progress_phases_are_ordered_and_finish_at_one_hundred_percent(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)
    progress: list[UploadProgress] = []

    result = service.upload(
        _meta(cover_path=str(tmp_path / "cover.png")),
        UploadSelection(video_path=str(_video(tmp_path))),
        on_progress=progress.append,
    )

    phases = tuple(item.phase for item in progress)
    assert result.success
    # 不带字幕的投稿会跳过 transcode / subtitle 两个阶段，所以这里是
    # ``UPLOAD_PHASES`` 的有序子序列而不是全等；带字幕的全量顺序另有用例覆盖。
    assert phases == tuple(
        phase
        for phase in UPLOAD_PHASES
        if phase not in {upload_service.PHASE_TRANSCODE, upload_service.PHASE_SUBTITLE}
    )
    assert all(phase in UPLOAD_PHASES for phase in phases)
    assert [UPLOAD_PHASES.index(phase) for phase in phases] == sorted(
        UPLOAD_PHASES.index(phase) for phase in phases
    )
    assert progress[-1].phase == PHASE_DONE
    assert progress[-1].percent == 100.0


def test_upload_accepts_none_as_the_progress_callback(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)

    result = service.upload(
        _meta(),
        UploadSelection(video_path=str(_video(tmp_path))),
        on_progress=None,
    )

    assert result.success
    assert events[-2:] == ["submit", "close"]


# ---------------------------------------------------------- error translation


@pytest.mark.parametrize(
    "raw_error",
    [
        requests.ConnectionError("requests transport exploded"),
        aiohttp.ClientConnectionError("aiohttp transport exploded"),
        TimeoutError("transport timed out"),
    ],
    ids=["requests", "aiohttp", "timeout"],
)
def test_transport_exceptions_from_the_client_become_network_errors(tmp_path, raw_error) -> None:
    events: list[str] = []
    client = FakeClient(events, upload_file=raw_error)
    service = _service(client, events)

    with pytest.raises(NetworkError) as excinfo:
        service.upload(_meta(), UploadSelection(video_path=str(_video(tmp_path))))

    assert isinstance(excinfo.value, BiliUploadError)
    assert str(excinfo.value) == "网络连接失败。请检查网络或代理设置。"
    assert type(raw_error).__name__ in excinfo.value.detail
    assert str(raw_error) in excinfo.value.detail
    assert str(raw_error) not in str(excinfo.value)
    assert client.close_calls == 1


@pytest.mark.parametrize(
    "stage, expected_type, expected_detail",
    [
        ("login_by_cookies", UploadFailedError, "登录失败"),
        ("upload_file", UploadFailedError, "视频上传失败"),
        ("cover_up", CoverFailedError, "封面上传失败"),
        ("submit", UploadFailedError, "稿件提交失败"),
    ],
    ids=["login", "upload", "cover", "submit"],
)
def test_unexpected_client_exceptions_become_the_stage_error(
    tmp_path, stage, expected_type, expected_detail
) -> None:
    diagnostic = f"raw {stage} failure"
    raw_error = RuntimeError(diagnostic)
    events: list[str] = []
    client = FakeClient(events, **{stage: raw_error})
    service = _service(client, events)

    with pytest.raises(expected_type) as excinfo:
        service.upload(
            _meta(cover_path=str(tmp_path / "cover.png")),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert isinstance(excinfo.value, BiliUploadError)
    assert type(excinfo.value) is expected_type
    assert excinfo.value is not raw_error
    assert excinfo.value.__cause__ is raw_error
    assert expected_detail in excinfo.value.detail
    assert "RuntimeError" in excinfo.value.detail
    assert diagnostic in excinfo.value.detail
    assert diagnostic not in str(excinfo.value)
    assert client.close_calls == 1


@pytest.mark.parametrize("base_exception", [KeyboardInterrupt(), SystemExit(7)])
def test_process_control_exceptions_are_not_translated(tmp_path, base_exception) -> None:
    events: list[str] = []
    client = FakeClient(events, upload_file=base_exception)
    service = _service(client, events)

    with pytest.raises(type(base_exception)) as excinfo:
        service.upload(_meta(), UploadSelection(video_path=str(_video(tmp_path))))

    assert excinfo.value is base_exception
    assert client.close_calls == 1


# ---------------------------------------------------------------- check_login


def test_check_login_returns_only_non_sensitive_account_fields() -> None:
    events: list[str] = []
    client = FakeClient(
        events,
        myinfo={
            "code": 0,
            "data": {
                "mid": "123",
                "name": "测试用户",
                "level": "6",
                "SESSDATA": FAKE_SESSDATA,
                "email": "private@example.test",
            },
        },
    )
    service = _service(client, events)

    result = service.check_login()

    assert result == {"uid": 123, "nickname": "测试用户", "level": 6}
    assert set(result) == {"uid", "nickname", "level"}
    assert FAKE_SESSDATA not in str(result)
    assert client.login_cookies == FAKE_COOKIES
    assert events == ["factory", "credentials", "login", "myinfo", "close"]
    assert client.close_calls == 1


def test_check_login_without_myinfo_data_raises_upload_failed() -> None:
    events: list[str] = []
    client = FakeClient(events, myinfo={"code": 0})
    service = _service(client, events)

    with pytest.raises(UploadFailedError) as excinfo:
        service.check_login()

    assert str(excinfo.value) == "投稿失败，请稍后重试。"
    assert excinfo.value.detail == "myinfo 返回中没有账号数据。"
    assert client.close_calls == 1


# ---------------------------------------------------------- submit response


def test_submit_success_without_data_warns_but_remains_successful(tmp_path, caplog) -> None:
    """稿件已被服务端接受时不能报失败，否则会诱导用户重复投稿。

    因此缺少 ``data`` 的真实行为是记录 warning，并返回空 ``bvid``、
    ``aid=None`` 的成功结果。
    """
    events: list[str] = []
    client = FakeClient(events, submit={"code": 0})
    service = _service(client, events)

    with caplog.at_level(logging.WARNING, logger="media_sink.upload_service"):
        result = service.upload(
            _meta(),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert result.success
    assert result.bvid == ""
    assert result.aid is None
    assert any("提交成功但返回中没有稿件编号。" in message for message in caplog.messages)
    assert client.close_calls == 1


# ------------------------------------------------------------------- 字幕阶段
#
# 这一节只测**编排**：真正的 srt/bcc 解析与 draft/save 请求形状归
# ``tests/test_bili_subtitles.py`` 管，这里把 ``wait_for_cid`` /
# ``upload_srt_file`` 两个接缝打桩，专门盯住服务层的契约——
# 稿件已经发布之后，字幕的任何失败都不能把这次投稿变成失败。


def _srt(tmp_path: Path, name: str = "sub.srt") -> Path:
    path = tmp_path / name
    path.write_text("1\n00:00:01,000 --> 00:00:02,000\n文本\n", encoding="utf-8")
    return path


def _patch_subtitles(
    monkeypatch,
    *,
    pages: Any = ({"cid": 111},),
    upload: Any = None,
) -> list[dict[str, Any]]:
    """打桩两个接缝，返回收到的 ``upload_srt_file`` 调用记录。"""
    calls: list[dict[str, Any]] = []

    def fake_wait(client, **kwargs: Any):
        if isinstance(pages, BaseException):
            raise pages
        return pages

    def fake_upload(client, **kwargs: Any):
        calls.append(dict(kwargs))
        if upload is None:
            return {}
        if isinstance(upload, BaseException):
            raise upload
        return upload(**kwargs) if callable(upload) else upload

    monkeypatch.setattr(upload_service, "wait_for_cid", fake_wait)
    monkeypatch.setattr(upload_service, "upload_srt_file", fake_upload)
    return calls


def test_no_subtitles_skips_both_extra_phases(tmp_path, monkeypatch) -> None:
    calls = _patch_subtitles(monkeypatch)
    events: list[str] = []
    client = FakeClient(events)
    phases: list[str] = []

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(video_path=str(_video(tmp_path))),
        on_progress=lambda progress: phases.append(progress.phase),
    )

    assert calls == []
    assert upload_service.PHASE_TRANSCODE not in phases
    assert upload_service.PHASE_SUBTITLE not in phases
    assert result.subtitles_attached == 0
    assert result.subtitle_warnings == ()


def test_subtitles_are_posted_after_submit_against_every_cid(tmp_path, monkeypatch) -> None:
    calls = _patch_subtitles(monkeypatch, pages=({"cid": 111}, {"cid": 222}))
    events: list[str] = []
    client = FakeClient(events)
    phases: list[str] = []

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
        on_progress=lambda progress: phases.append(progress.phase),
    )

    # B-12：一条字幕轨贴到两个分P，算「1 条轨成功」而不是 2——用户选了几条字幕，
    # 这个数就要能和它对上。逐分P的结果在 attach_details 里。
    assert result.success and result.subtitles_attached == 1
    assert [(item.cid, item.ok) for item in result.attach_details] == [
        (111, True),
        (222, True),
    ]
    # 多分P是隐含策略，必须显式说出来。
    assert any("每一个分P" in warning for warning in result.subtitle_warnings)
    assert [call["cid"] for call in calls] == [111, 222]
    assert {call["lan"] for call in calls} == {"zh"}
    # 每条字幕都要带上稿件编号，且 oid 走的是 cid 而不是 aid。
    assert all(call["bvid"] == "BV1fake" and call["aid"] == 24680 for call in calls)
    # 顺序：提交完成之后才谈字幕，而且传输在这之后才关闭。
    assert events.index("submit") < events.index("close")
    assert phases.index(upload_service.PHASE_SUBMIT) < phases.index(
        upload_service.PHASE_TRANSCODE
    )
    assert phases.index(upload_service.PHASE_TRANSCODE) < phases.index(
        upload_service.PHASE_SUBTITLE
    )
    assert phases[-1] == PHASE_DONE


def test_subtitle_failure_never_fails_a_published_archive(tmp_path, monkeypatch) -> None:
    """稿件已经发布了，字幕失败若报成投稿失败，用户一重试就会重复投稿。"""
    _patch_subtitles(
        monkeypatch,
        upload=MetaInvalidError(detail="字幕语言代码 'zh-CN' 会被B站拒绝"),
    )
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
    )

    assert result.success is True
    assert result.bvid == "BV1fake"
    assert result.subtitles_attached == 0
    assert len(result.subtitle_warnings) == 1
    # 警告里必须同时有用户向文案和服务端诊断，只留一半就没法定位。
    warning = result.subtitle_warnings[0]
    assert "字幕（zh）上传失败" in warning
    assert "zh-CN" in warning
    assert client.close_calls == 1


def test_partially_failed_multipart_subtitle_counts_the_track_once(
    tmp_path, monkeypatch
) -> None:
    """B-12：两个分P、一条字幕、第二个分P失败 —— 轨算成功 1 条，警告要指到分P。"""

    def upload(**kwargs: Any):
        if kwargs["cid"] == 222:
            raise MetaInvalidError(detail="该分P拒绝了这条字幕")
        return {}

    _patch_subtitles(
        monkeypatch, pages=({"cid": 111}, {"cid": 222}), upload=upload
    )
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
    )

    assert result.success is True
    assert result.subtitles_attached == 1
    failed = [warning for warning in result.subtitle_warnings if "上传失败" in warning]
    assert len(failed) == 1
    # 用户要能据此手工补传：警告必须说清是哪个分P、哪个 cid。
    assert "分P 2/2" in failed[0] and "222" in failed[0]
    assert [(item.cid, item.ok) for item in result.attach_details] == [
        (111, True),
        (222, False),
    ]


def test_transcode_timeout_becomes_a_warning(tmp_path, monkeypatch) -> None:
    _patch_subtitles(monkeypatch, pages=UploadFailedError(detail="等待转码超时"))
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
    )

    assert result.success is True
    assert result.subtitles_attached == 0
    assert any("等待转码失败" in warning for warning in result.subtitle_warnings)


def test_cancelling_during_transcode_keeps_the_upload_successful(
    tmp_path, monkeypatch
) -> None:
    """投稿已经完成，此时取消只该放弃字幕，不该把稿件标成已取消。"""
    _patch_subtitles(monkeypatch, pages=CancelledError())
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
    )

    assert result.success is True
    assert result.bvid == "BV1fake"
    assert any("已取消" in warning for warning in result.subtitle_warnings)


def test_cancelling_in_the_subtitle_phase_stops_the_remaining_posts(
    tmp_path, monkeypatch
) -> None:
    """取消在字幕阶段是「停在下一个 POST 之前」，不是把剩下的全发完（N-14）。

    稿件已经发布，所以结果仍是成功；能保证的是剩余分P/轨不再发出去，并把这件事
    写进字幕警告里。
    """
    calls = _patch_subtitles(monkeypatch, pages=({"cid": 111}, {"cid": 222}))
    events: list[str] = []
    client = FakeClient(events)
    cancel_event = threading.Event()

    def cancel_when_subtitles_start(progress) -> None:
        if progress.phase == upload_service.PHASE_SUBTITLE:
            cancel_event.set()

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
        on_progress=cancel_when_subtitles_start,
        cancel_event=cancel_event,
    )

    assert calls == [], "取消之后一个分P都不该再收到字幕 POST"
    assert result.success is True and result.bvid == "BV1fake"
    assert result.subtitles_attached == 0
    assert any("已取消上传字幕" in warning for warning in result.subtitle_warnings)


def test_cancelling_between_parts_keeps_what_was_already_attached(
    tmp_path, monkeypatch
) -> None:
    """进行中的那一次 POST 没有硬取消入口，但它之后的分P必须停下（N-14）。"""
    cancel_event = threading.Event()

    def upload_then_cancel(**kwargs):
        cancel_event.set()
        return {}

    calls = _patch_subtitles(
        monkeypatch,
        pages=({"cid": 111}, {"cid": 222}),
        upload=upload_then_cancel,
    )
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
        cancel_event=cancel_event,
    )

    assert [call["cid"] for call in calls] == [111]
    # 已经贴上的那一条照常算数：它确实在稿件上。
    assert result.success is True and result.subtitles_attached == 1
    assert [(item.cid, item.ok) for item in result.attach_details] == [(111, True)]
    assert any("已取消上传字幕" in warning for warning in result.subtitle_warnings)


def test_missing_archive_ids_warns_instead_of_addressing_the_wrong_video(
    tmp_path, monkeypatch
) -> None:
    calls = _patch_subtitles(monkeypatch)
    events: list[str] = []
    client = FakeClient(events, submit={"code": 0})

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
    )

    assert result.success is True
    assert calls == [], "没有稿件编号时绝不能猜一个 cid 去挂字幕"
    assert any("无法定位分P" in warning for warning in result.subtitle_warnings)


def test_every_subtitle_phase_is_declared_in_upload_phases() -> None:
    assert upload_service.PHASE_TRANSCODE in UPLOAD_PHASES
    assert upload_service.PHASE_SUBTITLE in UPLOAD_PHASES
    assert UPLOAD_PHASES.index(upload_service.PHASE_TRANSCODE) > UPLOAD_PHASES.index(
        upload_service.PHASE_SUBMIT
    )
    assert UPLOAD_PHASES[-1] == PHASE_DONE


def test_a_subtitled_upload_emits_every_declared_phase(tmp_path, monkeypatch) -> None:
    """与上面那条互补：带字幕时 ``UPLOAD_PHASES`` 应当被走满。"""
    _patch_subtitles(monkeypatch)
    events: list[str] = []
    client = FakeClient(events)
    progress: list[UploadProgress] = []

    result = _service(client, events).upload(
        _meta(cover_path=str(tmp_path / "cover.png")),
        UploadSelection(
            video_path=str(_video(tmp_path)),
            subtitles=(SubtitleTrack(path=str(_srt(tmp_path)), lan="zh"),),
        ),
        on_progress=progress.append,
    )

    assert result.success
    assert tuple(item.phase for item in progress) == UPLOAD_PHASES
    assert progress[-1].percent == 100.0


# ------------------------------------------------------- 提交失败后的免重传重投


def _resume_for(
    video: Path, videos=(UPLOADED_PART,), *, digest: str | None = None
) -> UploadResume:
    stat = video.stat()
    return UploadResume(
        videos=tuple(dict(part) for part in videos),
        video_path=str(video),
        video_size=stat.st_size,
        video_mtime_ns=stat.st_mtime_ns,
        video_digest=(
            hashlib.sha256(video.read_bytes()).hexdigest() if digest is None else digest
        ),
    )


def test_a_submit_rejection_hands_the_uploaded_parts_back_on_the_error(tmp_path) -> None:
    """简介过长之类的拒绝发生在视频传完之后，分片必须随错误一起交回调用方。

    这是整条免重传路径的入口：拿不到分片，UI 就只能让用户重传几个 GB。
    """
    events: list[str] = []
    client = FakeClient(events, submit=UploadFailedError("desc too long"))
    video = _video(tmp_path)

    with pytest.raises(BiliUploadError) as excinfo:
        _service(client, events).upload(
            _meta(), UploadSelection(video_path=str(video))
        )

    resume = excinfo.value.resume
    assert isinstance(resume, UploadResume)
    assert resume.videos == (UPLOADED_PART,)
    assert resume.video_path == str(video)
    assert resume.video_size == video.stat().st_size


def test_a_cover_failure_after_the_transfer_also_hands_the_parts_back(tmp_path) -> None:
    """封面在上传之后、提交之前，同样不该让用户为一次重试重传视频。"""
    events: list[str] = []
    client = FakeClient(events, cover_up=CoverFailedError("rejected"))
    video = _video(tmp_path)

    with pytest.raises(BiliUploadError) as excinfo:
        _service(client, events).upload(
            _meta(cover_path=str(tmp_path / "cover.png")),
            UploadSelection(video_path=str(video)),
        )

    assert isinstance(excinfo.value.resume, UploadResume)
    assert excinfo.value.resume.videos == (UPLOADED_PART,)


def test_a_failure_before_the_transfer_has_nothing_to_resume(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events, upload_file=UploadFailedError("connection reset"))

    with pytest.raises(BiliUploadError) as excinfo:
        _service(client, events).upload(
            _meta(), UploadSelection(video_path=str(_video(tmp_path)))
        )

    assert excinfo.value.resume is None


def test_a_resumed_upload_skips_the_transfer_and_submits_the_stored_parts(
    tmp_path,
) -> None:
    """带着上次的分片重投：不再调用 ``upload_file``，但提交的 videos 一模一样。"""
    events: list[str] = []
    client = FakeClient(events)
    video = _video(tmp_path)
    progress: list[UploadProgress] = []

    result = _service(client, events).upload(
        _meta(desc="改短之后的简介"),
        UploadSelection(video_path=str(video)),
        on_progress=progress.append,
        resume=_resume_for(video),
    )

    assert result.success
    assert client.upload_calls == []
    assert "upload" not in events
    assert client.submitted_payloads[0]["videos"] == [UPLOADED_PART]
    # 跳过传输不等于跳过进度：界面仍需要一个 100% 的上传阶段，否则那一格空着。
    uploads = [item for item in progress if item.phase == PHASE_UPLOAD]
    assert [item.percent for item in uploads] == [100.0]


def test_a_resume_whose_file_changed_falls_back_to_a_full_upload(tmp_path) -> None:
    """用户重投前换了视频，分片就作废——宁可重传，也不能张冠李戴。"""
    events: list[str] = []
    client = FakeClient(events)
    video = _video(tmp_path)
    resume = _resume_for(video)
    video.write_bytes(b"a completely different, longer set of video bytes")

    result = _service(client, events).upload(
        _meta(), UploadSelection(video_path=str(video)), resume=resume
    )

    assert result.success
    assert len(client.upload_calls) == 1
    assert client.submitted_payloads[0]["videos"] == [UPLOADED_PART]


def test_an_equally_long_replacement_with_the_same_mtime_still_reuploads(
    tmp_path,
) -> None:
    """N-02：路径、大小、``mtime_ns`` 三者全等也不能证明内容没变。

    这是最坏的一种「张冠李戴」：界面说「视频无需重传」，实际提交的却是上一份
    已经传到 B 站的旧视频，而且发出去就撤不回来。触发方式一点也不刁钻——先失败
    一次，再用等长内容覆盖同一路径（剪辑软件重新导出、同步工具回写都会这样），
    然后 ``os.utime`` 把时间戳恢复原样即可。上一版用例把替换文件写得**更长**，
    于是只验证了「大小变了」这条廉价否决，真正的漏洞从未被覆盖。
    """
    events: list[str] = []
    client = FakeClient(events)
    video = _video(tmp_path)
    original = video.read_bytes()
    stat = video.stat()
    resume = _resume_for(video)

    replacement = bytes(byte ^ 0xFF for byte in original)
    assert len(replacement) == len(original) and replacement != original
    video.write_bytes(replacement)
    os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert video.stat().st_size == resume.video_size
    assert video.stat().st_mtime_ns == resume.video_mtime_ns

    result = _service(client, events).upload(
        _meta(), UploadSelection(video_path=str(video)), resume=resume
    )

    assert result.success
    assert len(client.upload_calls) == 1, "内容变了就必须重传"
    assert client.submitted_payloads[0]["videos"] == [UPLOADED_PART]


def test_a_resume_without_a_content_digest_is_never_reused(tmp_path) -> None:
    """N-02：旧版本留下的、没有摘要的 resume 不能证明内容一致，只能重传。"""
    events: list[str] = []
    client = FakeClient(events)
    video = _video(tmp_path)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(video_path=str(video)),
        resume=_resume_for(video, digest=""),
    )

    assert result.success
    assert len(client.upload_calls) == 1


def test_a_failed_attempt_hands_back_a_resume_carrying_the_content_digest(
    tmp_path,
) -> None:
    """服务自己产生的 resume 必须带摘要，否则下一次重投永远退化成全量重传。"""
    events: list[str] = []
    client = FakeClient(events, submit=UploadFailedError("简介过长"))
    video = _video(tmp_path)

    with pytest.raises(BiliUploadError) as excinfo:
        _service(client, events).upload(
            _meta(), UploadSelection(video_path=str(video))
        )

    resume = excinfo.value.resume
    assert isinstance(resume, UploadResume)
    assert resume.video_digest == hashlib.sha256(video.read_bytes()).hexdigest()


def test_an_empty_resume_is_treated_as_no_resume(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)
    video = _video(tmp_path)

    result = _service(client, events).upload(
        _meta(),
        UploadSelection(video_path=str(video)),
        resume=_resume_for(video, videos=()),
    )

    assert result.success
    assert len(client.upload_calls) == 1


# ------------------------------------------------- 账号绑定（N-01，服务层一半）


def test_a_matching_account_identity_lets_the_upload_run(tmp_path) -> None:
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events, account_identity="uid=1|gen=A").upload(
        _meta(),
        UploadSelection(video_path=str(_video(tmp_path))),
        expected_account="uid=1|gen=A",
    )

    assert result.success
    assert client.submitted_payloads


def test_an_upload_bound_to_another_account_fails_before_anything_is_sent(
    tmp_path,
) -> None:
    """确认时是账号 A，启动时凭据已是 B：必须在登录之前就停下。"""
    events: list[str] = []
    client = FakeClient(events)

    with pytest.raises(AccountChangedError) as excinfo:
        _service(client, events, account_identity="uid=2|gen=B").upload(
            _meta(),
            UploadSelection(video_path=str(_video(tmp_path))),
            expected_account="uid=1|gen=A",
        )

    _assert_no_network_step(events)
    assert not bool(getattr(excinfo.value, "published_unknown", False))
    # 报错文本不得泄露任何凭据内容。
    assert FAKE_SESSDATA not in f"{excinfo.value}{excinfo.value.detail}"


def test_an_unreadable_account_identity_counts_as_a_mismatch(tmp_path) -> None:
    """读不出来不是「还是同一个号」——这条检查存在的前提就是凭据可能被换过。"""
    events: list[str] = []
    client = FakeClient(events)

    with pytest.raises(AccountChangedError):
        _service(client, events, account_identity="").upload(
            _meta(),
            UploadSelection(video_path=str(_video(tmp_path))),
            expected_account="uid=1|gen=A",
        )

    _assert_no_network_step(events)


def test_an_unbound_upload_keeps_the_old_behaviour(tmp_path) -> None:
    """没有确认步骤的调用方（``expected_account=""``）不受影响。"""
    events: list[str] = []
    client = FakeClient(events)

    result = _service(client, events, account_identity="uid=9|gen=Z").upload(
        _meta(), UploadSelection(video_path=str(_video(tmp_path)))
    )

    assert result.success


def test_account_identity_is_a_never_raising_read_through(tmp_path) -> None:
    """GUI 用它来给任务打标记，凭据缺失只是「没有绑定」，不是错误。"""
    events: list[str] = []

    class Exploding:
        def account_identity(self) -> str:
            raise CredentialNotFoundError("没有凭据文件")

    service = UploadService(
        credential_store=Exploding(),
        client_factory=lambda: FakeClient(events),
    )
    assert service.account_identity() == ""

    without = UploadService(
        credential_store=object(),
        client_factory=lambda: FakeClient(events),
    )
    assert without.account_identity() == ""


# ------------------------------------------- 不可逆点：提交结果不确定（N-03）


def test_an_ambiguous_submit_reaches_the_caller_as_possibly_published(tmp_path) -> None:
    """``submit_web`` 判定为「说不清」之后，服务层不得把它降级成普通失败。

    ``published_unknown`` 是 GUI 唯一能据以显示「先去创作中心核查」的事实；
    同时分片仍然有效，重投不该再传一遍几个 GB。
    """
    events: list[str] = []
    client = FakeClient(
        events, submit=SubmitAmbiguousError(detail="HTTP 200: submit response is not a JSON object: list")
    )
    video = _video(tmp_path)

    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _service(client, events).upload(
            _meta(), UploadSelection(video_path=str(video))
        )

    assert bool(getattr(excinfo.value, "published_unknown", False))
    assert isinstance(excinfo.value.resume, UploadResume)
    assert excinfo.value.resume.video_digest


# ------------------------------------------- N-10：未发布标题不进普通日志


PRIVATE_TITLE = "未发布的私密标题 PRIVATE_UNPUBLISHED_ATLAS_927"


def test_a_failed_login_never_logs_the_unpublished_title(tmp_path, caplog) -> None:
    """N-10：连凭据都没有、一个字节都没发出去，标题也不该留在日志里。"""
    events: list[str] = []
    client = FakeClient(events)
    service = _service(
        client, events, credential_error=CredentialNotFoundError("没有凭据")
    )

    with caplog.at_level(logging.INFO, logger="media_sink.upload_service"):
        with pytest.raises(CredentialNotFoundError):
            service.upload(
                _meta(title=PRIVATE_TITLE),
                UploadSelection(video_path=str(_video(tmp_path))),
            )

    assert "[upload] 准备投稿" in caplog.text, "前提：这条日志真的产生了"
    assert PRIVATE_TITLE not in caplog.text
    assert "PRIVATE_UNPUBLISHED_ATLAS_927" not in caplog.text
    # 仍然留下足以关联同一次投稿的非敏感线索。
    assert "video.mp4" in caplog.text
    assert f"len={len(PRIVATE_TITLE)}" in caplog.text
    _assert_no_network_step(events)


def test_the_submit_log_line_carries_a_digest_instead_of_the_title(
    tmp_path, caplog
) -> None:
    """N-10：不可逆点之前的最后一条日志同样只写摘要。"""
    events: list[str] = []
    client = FakeClient(
        events, submit=UploadFailedError("简介过长")
    )
    service = _service(client, events)

    with caplog.at_level(logging.INFO, logger="media_sink.upload_service"):
        with pytest.raises(UploadFailedError):
            service.upload(
                _meta(title=PRIVATE_TITLE),
                UploadSelection(video_path=str(_video(tmp_path))),
            )

    assert "[upload] 提交稿件" in caplog.text, "前提：这条日志真的产生了"
    assert PRIVATE_TITLE not in caplog.text
    assert "字段=" in caplog.text, "字段名仍然是有诊断价值的部分"


def test_a_published_archive_may_be_logged_by_its_public_ids(tmp_path, caplog) -> None:
    """正向对照：发布成功之后记录的是 bvid/aid，稿件此刻已经是公开的。"""
    events: list[str] = []
    client = FakeClient(events)
    service = _service(client, events)

    with caplog.at_level(logging.INFO, logger="media_sink.upload_service"):
        result = service.upload(
            _meta(title=PRIVATE_TITLE),
            UploadSelection(video_path=str(_video(tmp_path))),
        )

    assert result.success is True
    assert "bvid=BV1fake" in caplog.text
    assert PRIVATE_TITLE not in caplog.text


def test_the_title_digest_is_stable_and_not_reversible() -> None:
    first = upload_service._unpublished(PRIVATE_TITLE)
    assert first == upload_service._unpublished(PRIVATE_TITLE)
    assert upload_service._unpublished("另一个标题") != first
    assert PRIVATE_TITLE not in first
    assert first.startswith(f"len={len(PRIVATE_TITLE)}/")
