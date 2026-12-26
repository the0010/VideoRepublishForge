"""Single-archive bilibili submission orchestration.

Upload-side mirror of ``media_source/download_service.py``: that module drives one
already-parsed video through yt-dlp, this one drives one already-produced local
file through the bilibili member center.  Both own a single task, never a queue or
any persisted task state; both take an ``on_progress`` callback plus a
``threading.Event`` for cancellation, and both raise their package's
``CancelledError`` instead of returning a "failed" result when that event fires --
``gui/online_video_queue.py``'s ``DownloadWorker`` distinguishes the two.

Layering, deliberately: this module composes ``media_sink.bili.credential``,
``media_sink.bili.client`` and ``media_sink.cover_builder``; none of them know
about each other, and nothing here imports Qt.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

import aiohttp
import requests

from core.redaction import redact_text

from .bili.client import PHASE_MERGE, PHASE_UPLOAD, BiliBiliClient, build_submit_payload
from .bili.credential import BiliCredentialStore
from .bili.subtitles import upload_srt_file, wait_for_cid
from .cover_builder import build_cover_from_image
from .errors import (
    AccountChangedError,
    BiliUploadError,
    CancelledError,
    CoverFailedError,
    MetaInvalidError,
    NetworkError,
    UploadFailedError,
    VideoNotFoundError,
    VideoUnreadableError,
    classify_bili_response,
)
from .models import (
    ArchiveMeta,
    SubtitleAttachDetail,
    UploadProgress,
    UploadResult,
    UploadResume,
    UploadSelection,
    UploadSettings,
    normalize_archive_meta,
    validate_archive_meta,
)
from .settings import DEFAULT_UPLOAD_SETTINGS, SUPPORTED_LINES

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Progress phases.  ``PHASE_UPLOAD`` / ``PHASE_MERGE`` are re-exported from
# ``bili.client`` so a UI has one complete list to switch on: ``upload_file``
# only ever reports those two, and everything before and after them would look
# like a frozen window without the stage markers below.
# --------------------------------------------------------------------------- #
PHASE_VALIDATE = "validate"
PHASE_LOGIN = "login"
PHASE_COVER = "cover"
PHASE_SUBMIT = "submit"
#: Waiting for bilibili to transcode far enough to expose a ``cid``.  Only
#: emitted when the selection carries subtitle tracks.
PHASE_TRANSCODE = "transcode"
#: Posting the bcc documents against each page's ``cid``.
PHASE_SUBTITLE = "subtitle"
PHASE_DONE = "done"

#: Every phase string ``upload()`` can emit, in the order they occur.
UPLOAD_PHASES: tuple[str, ...] = (
    PHASE_VALIDATE,
    PHASE_LOGIN,
    PHASE_UPLOAD,
    PHASE_MERGE,
    PHASE_COVER,
    PHASE_SUBMIT,
    PHASE_TRANSCODE,
    PHASE_SUBTITLE,
    PHASE_DONE,
)

#: Fallback line when neither the selection nor the settings name a supported one.
_FALLBACK_LINE = "AUTO"
#: Chunk-task bounds, kept identical to ``settings._integer(..., 1, 16)``.
_MIN_THREADS = 1
_MAX_THREADS = 16

__all__ = [
    "PHASE_COVER",
    "PHASE_DONE",
    "PHASE_LOGIN",
    "PHASE_MERGE",
    "PHASE_SUBMIT",
    "PHASE_SUBTITLE",
    "PHASE_TRANSCODE",
    "PHASE_UPLOAD",
    "PHASE_VALIDATE",
    "UPLOAD_PHASES",
    "UploadService",
]


class UploadService:
    """Submit one archive: validate -> login -> upload -> cover -> submit.

    Every collaborator is injected so the whole orchestration is testable without
    a network: ``credential_store`` supplies the cookies, ``client_factory``
    builds the HTTP client, and ``cover_builder`` turns a local image into the
    JPEG bytes ``BiliBiliClient.cover_up`` wants.  The constructor performs no IO
    at all -- not even a credential existence check -- so building the service is
    free and every failure surfaces from ``upload()`` where a caller can report it.
    """

    def __init__(
        self,
        settings: UploadSettings | None = None,
        *,
        credential_store: BiliCredentialStore | None = None,
        client_factory: Callable[[], BiliBiliClient] | None = None,
        cover_builder: Callable[[str], bytes] | None = None,
        ffmpeg_path: str | Path | None = None,
        ffprobe_path: str | Path | None = None,
    ) -> None:
        self.settings = settings or DEFAULT_UPLOAD_SETTINGS
        # ``credential_dir`` is a *setting*, so honouring it here keeps the caller
        # from having to build the store twice; ``BiliCredentialStore.__init__``
        # only joins paths, it never touches the filesystem.
        self.credential_store = credential_store or BiliCredentialStore(
            self.settings.credential_dir or None
        )
        self.client_factory = client_factory or BiliBiliClient
        # ``media_sink`` has no tool-path setting of its own (see
        # ``cover_builder._resolve_tool``), so the ffmpeg/ffprobe locations the
        # application's component resolver already picked are injected here.
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self._cover_builder = cover_builder or self._default_cover_builder

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def upload(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        on_progress: Callable[[UploadProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
        resume: UploadResume | None = None,
        expected_account: str = "",
    ) -> UploadResult:
        """Run one full submission and return its ``UploadResult``.

        Raises a :class:`~media_sink.errors.BiliUploadError` subclass for every
        failure, including cancellation (:class:`CancelledError`).  A cancelled
        upload is never reported as ``UploadResult(success=False)``: the caller
        has to be able to tell "the user stopped this" from "bilibili said no",
        exactly as on the download side.

        ``resume`` is an :class:`~media_sink.models.UploadResume` handed back by a
        previous failed attempt (it rides out on ``BiliUploadError.resume``).  When
        it still matches the local file, the video transfer is skipped entirely and
        the run starts at the cover -- which is the whole point: a submission
        rejected for an over-long 简介 must not cost another full upload.  Every
        failure from the cover onwards carries a fresh ``resume`` back out.

        ``expected_account`` is the non-sensitive
        :meth:`~media_sink.bili.credential.BiliCredentialStore.account_identity`
        captured when the user confirmed this submission.  Passing it binds the
        run to *that* account: a queue can hold a task for minutes while the user
        imports a different credential, and "whatever is installed when a slot
        frees up" is not what anybody confirmed.  A mismatch fails the upload
        before login, so nothing has been sent.  Empty means "not bound" and is
        the old behaviour, for callers that have no confirmation step.
        """
        _raise_if_cancelled(cancel_event)

        # 1. Metadata -------------------------------------------------------
        clean_meta = normalize_archive_meta(meta)
        self._emit(on_progress, PHASE_VALIDATE, selection.video_path)
        validation = validate_archive_meta(clean_meta)
        if not validation.valid:
            raise MetaInvalidError("；".join(validation.errors))
        for warning in validation.warnings:
            logger.warning("[upload] 稿件校验提醒：%s", _safe(warning))

        # 2. Local video file ----------------------------------------------
        _raise_if_cancelled(cancel_event)
        video_path = self._validate_video(selection.video_path)
        display_name = video_path.name
        logger.info(
            "[upload] 准备投稿：文件=%s, 标题摘要=%s, 分区=%s, 版权=%s",
            _safe(display_name),
            _unpublished(clean_meta.title),
            clean_meta.tid,
            clean_meta.copyright,
        )

        line = self._resolve_line(selection)
        threads = self._resolve_threads(selection)

        client = self.client_factory()
        #: Flipped exactly once, immediately after ``client.submit`` was accepted.
        #: Nothing resets it: crossing the irreversible point is not undoable.
        published = False
        published_bvid = ""
        try:
            # 3. Credential + login -----------------------------------------
            _raise_if_cancelled(cancel_event)
            self._emit(on_progress, PHASE_LOGIN, display_name)
            # Credential errors are already the right type (CredentialNotFound /
            # CookieInvalid / CookieExpired), so they travel up untouched.
            cookies = self.credential_store.ensure_usable()
            # Before the first network call and long before the irreversible one:
            # the credential on disk now must be the one the submission was
            # confirmed under, or this archive would be published to whichever
            # account happens to be installed when a queue slot frees up (N-01).
            self._require_confirmed_account(expected_account)
            with _translated("登录失败"):
                client.login_by_cookies(cookies)

            # 4. Video upload ------------------------------------------------
            _raise_if_cancelled(cancel_event)
            reusable = _reusable_resume(resume, video_path)
            if reusable is not None:
                videos = [dict(video) for video in reusable.videos]
                logger.info(
                    "[upload] 复用上次已传完的视频分片，跳过重传：%s", _safe(display_name)
                )
                self._emit(on_progress, PHASE_UPLOAD, display_name, percent=100.0)
            else:
                with _translated("视频上传失败"):
                    part = client.upload_file(
                        str(video_path),
                        lines=line,
                        tasks=threads,
                        on_progress=on_progress,
                        cancel_event=cancel_event,
                    )
                videos = [dict(part)]

            # From here on the bytes are already on bilibili's side, so every
            # failure hands the caller a way to retry without paying for the
            # transfer twice -- rejected metadata (an over-long 简介, a bad tag) is
            # exactly the failure a user hits repeatedly, and re-uploading several
            # gigabytes to fix a text field is the thing to avoid.
            resume_state = _resume_for(videos, video_path)
            try:
                # 5. Cover (optional) ------------------------------------------
                _raise_if_cancelled(cancel_event)
                cover_url = self._upload_cover(
                    client, clean_meta, on_progress, cancel_event
                )

                # 6. Submit ----------------------------------------------------
                _raise_if_cancelled(cancel_event)
                self._emit(on_progress, PHASE_SUBMIT, display_name)
                payload = build_submit_payload(clean_meta, videos=videos, cover_url=cover_url)
                # Never log the payload: it carries the user's description and
                # dynamic text.  The title is not logged either while the archive
                # is still unpublished -- field names plus the title's digest are
                # enough to debug a rejection (N-10).
                logger.info(
                    "[upload] 提交稿件：文件=%s, 标题摘要=%s, 字段=%s",
                    _safe(display_name),
                    _unpublished(clean_meta.title),
                    ",".join(sorted(payload)),
                )
                with _translated("稿件提交失败"):
                    response = client.submit(payload)
            except BiliUploadError as error:
                # Cancellation included: the user stopping a submit does not make
                # the uploaded parts any less reusable.
                error.resume = resume_state
                raise

            bvid, aid = _extract_ids(response)
            # The irreversible point, recorded as an explicit domain fact rather
            # than inferred later from whatever progress phase happened to be
            # reported last: from here on the archive exists, so every exception
            # leaving this method must say so (see ``_mark_published`` below).
            published = True
            published_bvid = bvid
            logger.info("[upload] 投稿成功：bvid=%s, aid=%s", bvid, aid)

            # 7. Subtitles (optional) -----------------------------------------
            # Deliberately *after* the submit and inside the same client: the
            # archive now exists, so from here on nothing may raise -- a subtitle
            # problem must not surface as a failed upload, or the caller retries
            # and publishes the video twice.  ``_attach_subtitles`` promises never
            # to raise; this net makes the promise structural instead of a
            # docstring claim, because "never raises" is not something a comment
            # can enforce over a function that parses server data.
            try:
                attached, warnings, attach_details = self._attach_subtitles(
                    client,
                    clean_meta,
                    selection,
                    bvid=bvid,
                    aid=aid,
                    display_name=display_name,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                )
            except Exception as error:  # noqa: BLE001 - published already; never fail here
                logger.exception("[upload] 字幕处理时出现意外错误，已降级为警告。")
                attached = 0
                attach_details = ()
                warnings = (
                    "字幕处理时出现意外错误，字幕需稍后手动补传："
                    f"{_safe(f'{type(error).__name__}: {error}')}",
                )
        except BaseException as error:
            if published:
                _mark_published(error, published_bvid)
            raise
        finally:
            # Mirrors ``DownloadService``'s finally-blocks: the transport is
            # released on success, failure and cancellation alike.
            _close_quietly(client)

        # Same reasoning as the subtitle net: ``on_progress`` is a Qt signal emit
        # on the GUI's side of the fence, and a slot raising must not turn an
        # archive that is already live into a FAILED task.
        try:
            self._emit(on_progress, PHASE_DONE, display_name, percent=100.0)
        except Exception:  # noqa: BLE001 - a progress callback cannot fail an upload
            logger.exception("[upload] 完成阶段的进度回调抛出异常，已忽略。")
        return UploadResult(
            bvid=bvid,
            aid=aid,
            success=True,
            subtitles_attached=attached,
            subtitle_warnings=warnings,
            attach_details=attach_details,
        )

    def _attach_subtitles(
        self,
        client: BiliBiliClient,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        bvid: str,
        aid: int | None,
        display_name: str,
        on_progress: Callable[[UploadProgress], None] | None,
        cancel_event: threading.Event | None,
    ) -> tuple[int, tuple[str, ...], tuple[SubtitleAttachDetail, ...]]:
        """Wait for transcoding, then post each subtitle track.  Never raises.

        Returns ``(attached_track_count, warnings, details)``.  Every failure mode
        -- no ids to address the archive by, transcoding timing out, one bad
        language code, the user cancelling mid-wait -- becomes a warning string,
        because the video is already published by the time this runs.

        ``attached_track_count`` counts **tracks**, not posts: the same track is
        posted to every part of the archive, so counting posts would report a
        number the user cannot match against the subtitles they picked.  The
        per-part outcome lives in ``details``.
        """
        tracks = tuple(selection.subtitles)
        if not tracks:
            return 0, (), ()
        if not bvid and aid is None:
            return (
                0,
                ("投稿已成功，但返回中没有稿件编号，无法定位分P，字幕需稍后手动补传。",),
                (),
            )

        self._emit(on_progress, PHASE_TRANSCODE, display_name)
        logger.info("[upload] 等待转码以取得 cid（%d 条字幕待上传）。", len(tracks))
        try:
            pages = wait_for_cid(
                client,
                aid=aid,
                bvid=bvid,
                on_wait=lambda _attempt: _raise_if_cancelled(cancel_event),
                # ``on_wait`` only fires *between* polls; the event is what lets
                # the 20 s wait itself be interrupted (B-06).
                cancel_event=cancel_event,
            )
        except CancelledError:
            logger.info("[upload] 用户在等待转码时取消，字幕未上传。")
            return 0, ("已取消等待转码，字幕未上传，可稍后单独补传。",), ()
        except BiliUploadError as error:
            return 0, (f"等待转码失败，字幕未上传：{_detailed(error)}",), ()

        # ``get_archive_pages`` only guarantees that ``cid`` is truthy, not that it
        # is an integer.  A bare ``int(page["cid"])`` is therefore a way for this
        # "never raises" function to raise *after* the archive is published, which
        # the caller can only report as a failed upload -- so a page whose cid is
        # unusable is skipped with a warning instead.
        warnings: list[str] = []
        cids: list[int] = []
        for page in pages:
            cid = _as_int(page.get("cid") if isinstance(page, Mapping) else None)
            if cid:
                cids.append(cid)
            else:
                warnings.append("有一个分P的 cid 无法识别，该分P字幕未上传。")
        if not cids:
            return 0, (*warnings, "未能取得任何可用 cid，字幕需稍后手动补传。"), ()

        page_total = len(cids)
        if page_total > 1:
            # The "one subtitle file, every part" policy is implicit in the loop
            # below and is usually wrong for a multi-part archive (the parts hold
            # different content).  The GUI only submits single files today, so this
            # is a warning rather than a refusal -- but it must not stay silent.
            warnings.append(
                f"稿件有 {page_total} 个分P，所选字幕将被贴到每一个分P；"
                "若各分P内容不同，请稍后手动调整。"
            )

        self._emit(on_progress, PHASE_SUBTITLE, display_name)
        details: list[SubtitleAttachDetail] = []
        attached = 0
        failures = 0
        # 取消在这一段是「停在下一个 POST 之前」，不是撤销：稿件已经发布，正在飞
        # 的那一次 POST 也没有硬取消入口。能保证的是剩下的轨和分P不再发出去，
        # 并把这件事作为「成功 + 字幕警告」交出去（N-14）。
        cancelled = False
        for track in tracks:
            if cancelled:
                break
            track_ok = False
            for index, cid in enumerate(cids, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                where = f"分P {index}/{page_total}，cid {cid}"
                ok = False
                try:
                    upload_srt_file(
                        client,
                        path=track.path,
                        cid=cid,
                        lan=track.lan,
                        aid=aid,
                        bvid=bvid,
                    )
                except BiliUploadError as error:
                    detail = _detailed(error)
                    warnings.append(f"字幕（{track.lan}）上传失败（{where}）：{detail}")
                    failures += 1
                except OSError as error:
                    detail = _safe(str(error))
                    warnings.append(f"字幕（{track.lan}）读取失败（{where}）：{detail}")
                    failures += 1
                else:
                    detail = ""
                    ok = True
                    track_ok = True
                details.append(
                    SubtitleAttachDetail(
                        lan=track.lan,
                        cid=cid,
                        page_index=index,
                        page_total=page_total,
                        ok=ok,
                        detail=detail,
                    )
                )
            if track_ok:
                # A track counts once, however many parts it was posted to.
                attached += 1
        if cancelled:
            logger.info("[upload] 用户在字幕阶段取消，剩余字幕未上传。")
            warnings.append(
                f"已取消上传字幕：{attached}/{len(tracks)} 条字幕已贴上，"
                "其余未上传，可稍后单独补传。稿件已发布，取消不会撤回它。"
            )
        logger.info(
            "[upload] 字幕完成：成功 %d 条轨（共 %d 条），失败 %d 次分P上传。",
            attached,
            len(tracks),
            failures,
        )
        return attached, tuple(warnings), tuple(details)

    def account_identity(self) -> str:
        """The non-sensitive account/generation fingerprint to bind a task to.

        A thin, never-raising wrapper over the credential store so a GUI can
        snapshot "which account did the user just confirm under" without
        importing ``media_sink.bili`` or handling credential errors: no
        credential simply means no binding to record.
        """
        reader = getattr(self.credential_store, "account_identity", None)
        if not callable(reader):
            return ""
        try:
            return str(reader() or "")
        except Exception:  # noqa: BLE001 - a missing/unreadable credential is not an error here
            logger.debug("[upload] 无法读取账号标识，本次不做账号绑定。")
            return ""

    def _require_confirmed_account(self, expected_account: str) -> None:
        """Refuse to continue under a credential the user never confirmed.

        An unreadable identity counts as a mismatch on purpose: the check exists
        precisely because the credential may have been swapped, and "cannot tell"
        is not "same account".
        """
        if not expected_account:
            return
        current = self.account_identity()
        if current == expected_account:
            return
        logger.warning("[upload] 确认时的投稿账号与当前凭据不一致，已停止本次投稿。")
        raise AccountChangedError(
            detail="确认投稿时记录的账号标识与当前凭据不一致（账号或凭据已重新导入）。"
        )

    def check_login(self) -> dict[str, Any]:
        """Read-only connectivity probe for the GUI's "测试登录" button.

        Returns only non-sensitive account fields (``uid`` / ``nickname`` /
        ``level``); the cookies themselves never leave the store, and nothing here
        writes anything.

        B-15, deliberate and *not* to be "optimised": this builds its own client
        and closes it, so the probe and a subsequent upload perform two TLS
        handshakes instead of one.  That cost is accepted on purpose -- sharing one
        long-lived client across the login probe and the upload queue would let
        cookies from one task leak into another, which is a correctness problem,
        while a second handshake is only a latency problem.
        """
        client = self.client_factory()
        try:
            cookies = self.credential_store.ensure_usable()
            with _translated("登录失败"):
                client.login_by_cookies(cookies)
                info = client.myinfo()
        finally:
            _close_quietly(client)

        if info.get("code") != 0:
            raise classify_bili_response(int(info.get("code", -1)), str(info.get("message", "")))
        data = info.get("data")
        if not isinstance(data, Mapping):
            raise UploadFailedError("myinfo 返回中没有账号数据。")
        return {
            "uid": _as_int(data.get("mid")),
            "nickname": str(data.get("name") or ""),
            "level": _as_int(data.get("level")) or 0,
        }

    # ------------------------------------------------------------------ #
    # Steps
    # ------------------------------------------------------------------ #
    @staticmethod
    def _validate_video(raw_path: str) -> Path:
        """Existence / readability / non-emptiness of the file about to be sent."""
        candidate = Path(raw_path) if raw_path else None
        if candidate is None or not str(raw_path).strip():
            raise VideoNotFoundError("未选择待投稿的视频文件。")
        try:
            if not candidate.is_file():
                raise VideoNotFoundError(f"文件不存在：{candidate}")
            if candidate.stat().st_size <= 0:
                raise VideoUnreadableError(f"文件为空：{candidate}")
            # Opening it is the only way to learn about a lock or an ACL before a
            # multi-gigabyte upload has already been negotiated.
            with candidate.open("rb") as handle:
                handle.read(1)
        except VideoNotFoundError:
            raise
        except OSError as error:
            raise VideoUnreadableError(f"{candidate}: {type(error).__name__}") from error
        return candidate

    def _upload_cover(
        self,
        client: BiliBiliClient,
        meta: ArchiveMeta,
        on_progress: Callable[[UploadProgress], None] | None,
        cancel_event: threading.Event | None,
    ) -> str:
        """Build and upload the user's cover, or return ``""`` when none was set.

        Two decisions live here.

        1. **No automatic frame grab.**  ``cover_path`` being empty means the user
           did not choose a cover, and bilibili will pick a frame itself -- which
           ``validate_archive_meta`` already says out loud as a warning.  Silently
           substituting a service-chosen frame would change what the user submits
           without telling them; picking a cover is a UI affordance, so the GUI
           calls ``media_sink.cover_builder.build_cover_from_video`` itself and
           puts the result into ``ArchiveMeta.cover_path``.

        2. **A failing cover aborts the submission.**  bilibili would accept the
           archive with an empty cover, so continuing is technically possible --
           but the user explicitly chose an image, and publishing their archive
           with a different (auto-picked) cover is a visible, public change they
           did not ask for and can only undo on bilibili's website.  Losing the
           uploaded bytes to a retry is the cheaper mistake, and
           ``CoverFailedError`` already carries EDIT_META/RETRY recovery hints.
        """
        cover_path = meta.cover_path.strip()
        if not cover_path:
            logger.info("[upload] 未指定封面，交由 B 站自动截取。")
            return ""

        self._emit(on_progress, PHASE_COVER, Path(cover_path).name)
        # ``build_cover_from_image`` raises CoverFailedError / VideoNotFoundError /
        # VideoUnreadableError / ToolNotFoundError -- all BiliUploadError subclasses
        # already, and ToolNotFoundError in particular must stay distinguishable
        # ("install ffmpeg" is not "pick another image").
        with _translated("封面处理失败", CoverFailedError):
            image_bytes = self._cover_builder(cover_path)
        _raise_if_cancelled(cancel_event)
        with _translated("封面上传失败", CoverFailedError):
            url = client.cover_up(image_bytes)
        if not url:
            raise CoverFailedError("封面接口没有返回图片地址。")
        return url

    def _default_cover_builder(self, cover_path: str) -> bytes:
        return build_cover_from_image(
            cover_path,
            ffmpeg_path=self.ffmpeg_path,
            ffprobe_path=self.ffprobe_path,
        )

    # ------------------------------------------------------------------ #
    # Transport options
    # ------------------------------------------------------------------ #
    def _resolve_line(self, selection: UploadSelection) -> str:
        """``UploadSelection.line`` overrides the setting whenever it is not ``None``.

        ``None`` is the "not set" sentinel, so an explicit ``"AUTO"`` really does
        override a non-AUTO stored setting.  A value outside ``SUPPORTED_LINES``
        is not an override: it falls through to the setting, which
        ``settings._line`` has already whitelisted.
        """
        selected = selection.line
        if selected is not None:
            candidate = selected.strip() if isinstance(selected, str) else ""
            if candidate in SUPPORTED_LINES:
                return candidate
            # Downgrading silently would strand a caller that mistyped a line
            # name: the upload just quietly runs on a different CDN and nothing
            # ever says so.  Log it; the fallback itself is still the right
            # behaviour, since an unknown line is not worth failing an upload
            # over.
            logger.warning(
                "忽略不受支持的上传线路 %r，回落到设置中的线路。", candidate or selected
            )
        configured = (self.settings.line or "").strip()
        return configured if configured in SUPPORTED_LINES else _FALLBACK_LINE

    def _resolve_threads(self, selection: UploadSelection) -> int:
        """Same ``None``-means-unset rule as ``_resolve_line``, plus 1..16 clamping.

        The bounds match ``settings._integer(..., minimum=1, maximum=16)`` so a
        per-submission override and a stored setting cannot disagree about what
        an out-of-range thread count means.
        """
        selected = selection.threads
        if selected is not None and isinstance(selected, int) and not isinstance(selected, bool):
            return _clamp_threads(selected)
        return _clamp_threads(int(self.settings.threads))

    # ------------------------------------------------------------------ #
    # Progress
    # ------------------------------------------------------------------ #
    @staticmethod
    def _emit(
        on_progress: Callable[[UploadProgress], None] | None,
        phase: str,
        filename: str = "",
        *,
        percent: float | None = None,
    ) -> None:
        """Report a stage boundary so the UI does not look frozen around them.

        ``BiliBiliClient.upload_file`` only reports ``upload``/``merge``; validation,
        login, the cover round trip and the submit call can each take seconds.
        """
        if on_progress is None:
            return
        on_progress(UploadProgress(phase=phase, percent=percent, filename=filename))


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _clamp_threads(value: int) -> int:
    return max(_MIN_THREADS, min(_MAX_THREADS, value))


def _resume_for(videos: list[dict[str, Any]], video_path: Path) -> UploadResume:
    """Snapshot the uploaded parts together with the file they came from."""
    size, mtime_ns = _file_fingerprint(video_path)
    return UploadResume(
        videos=tuple(dict(video) for video in videos),
        video_path=str(video_path),
        video_size=size,
        video_mtime_ns=mtime_ns,
        video_digest=_file_digest(video_path),
    )


def _reusable_resume(
    resume: UploadResume | None, video_path: Path
) -> UploadResume | None:
    """Return ``resume`` only when it demonstrably holds *this content*.

    A mismatch is not an error: the user is free to re-encode or swap the file
    between attempts, and the only correct answer then is a full re-upload.

    Path, size and mtime are only the cheap veto.  What licenses the reuse is the
    content digest (N-02): an equally long replacement whose ``mtime_ns`` was
    restored matches all three of the cheap fields while the parts on bilibili's
    side still hold the *previous* video, and re-submitting them publishes
    content the user never chose -- silently, and irreversibly.  A resume with no
    digest (written before this check existed, or produced from a file that could
    not be read back) therefore does not qualify either: "unknown content" has to
    behave like "different content", or the whole check is optional in exactly
    the case it was written for.
    """
    if resume is None or not resume.videos:
        return None
    size, mtime_ns = _file_fingerprint(video_path)
    same_file = os.path.normcase(os.path.abspath(resume.video_path)) == os.path.normcase(
        os.path.abspath(str(video_path))
    )
    if same_file and resume.video_size == size and resume.video_mtime_ns == mtime_ns:
        if resume.video_digest and resume.video_digest == _file_digest(video_path):
            return resume
        logger.info(
            "[upload] 上次的分片无法证明与当前文件内容一致（缺少或不匹配的内容摘要），"
            "改为完整重传。"
        )
        return None
    logger.info("[upload] 上次的分片与当前视频文件对不上，改为完整重传。")
    return None


def _file_fingerprint(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
    except OSError:
        return 0, 0
    return stat.st_size, stat.st_mtime_ns


#: One read of this many bytes at a time; large enough that hashing a multi-GB
#: video is bound by the disk rather than by Python, small enough to stay off the
#: large-object heap.
_DIGEST_CHUNK_BYTES = 4 * 1024 * 1024


def _file_digest(path: Path) -> str:
    """SHA-256 of the file's bytes, or ``""`` when it cannot be read.

    An extra full read is the price of the guarantee, and it is the right trade:
    the alternative to reading the file once more is re-uploading it in full (or
    publishing the wrong content).  ``""`` on failure is safe because
    :func:`_reusable_resume` refuses to reuse anything it cannot prove.
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_DIGEST_CHUNK_BYTES), b""):
                digest.update(chunk)
    except OSError:
        logger.debug("[upload] 无法读取视频内容以计算摘要：%s", type(path).__name__)
        return ""
    return digest.hexdigest()


def _mark_published(error: BaseException, bvid: str) -> None:
    """Stamp "the archive may already exist" onto an escaping exception.

    Same mechanism as ``error.resume = resume_state`` a few lines up: the service
    layer has knowledge the GUI cannot reconstruct, and the exception object is
    the only channel that survives the thread hop into ``UploadWorker.failed``.
    Attribute assignment can fail on an exotic exception class (``__slots__``),
    and this runs on a failure path, so it must never be the thing that raises.
    """
    try:
        error.published_unknown = True  # type: ignore[attr-defined]
        if bvid:
            error.published_bvid = bvid  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - defensive only
        logger.debug("[upload] 无法在异常上记录已发布标记：%s", type(error).__name__)


def _detailed(error: BiliUploadError) -> str:
    """User-facing message plus the diagnostic detail, both redacted.

    ``BiliUploadError`` splits the two on purpose and its contract says both must
    reach the user (see the class docstring).  Subtitle warnings are the one place
    in this module with no "show details" affordance to expand into, so they are
    joined here rather than silently dropping the half that names the actual
    server code.
    """
    detail = getattr(error, "detail", "")
    return _safe(f"{error}（{detail}）" if detail else str(error))


def _safe(text: str) -> str:
    """Every log argument goes through the single redaction implementation."""
    return redact_text(str(text))


def _unpublished(text: str) -> str:
    """Render user-authored, not-yet-published text as a length plus a short digest.

    ``_safe`` only strips things that *look* like credentials; a 稿件标题 is
    ordinary prose, so it goes through untouched and lands in ``subforge.log``
    and the GUI log -- even when the upload never reaches the network because no
    credential is installed (N-10).  A private title is exactly what the user
    has not published yet, and a log file is the one thing they hand out when
    asking for help.

    What survives is what correlates two log lines: the length, and eight hex
    digits of a SHA-256 that cannot be read back into the title.  The archive's
    真实标题 only ever appears after ``client.submit`` was accepted, next to the
    bvid that already made it public.
    """
    value = str(text)
    if not value:
        return "len=0"
    digest = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"len={len(value)}/{digest}"


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    """The single cancellation check point, same semantics as the download side."""
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()


def _close_quietly(client: BiliBiliClient) -> None:
    close = getattr(client, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception as error:  # pragma: no cover - closing must never mask a result
        logger.debug("[upload] 关闭会话时出错：%s", type(error).__name__)


class _translated:
    """Context manager turning any stray exception into a ``BiliUploadError``.

    ``BiliBiliClient`` classifies everything that goes through ``_request_json``,
    but the raw ``requests`` / ``aiohttp`` / ``OSError`` paths around it (a
    ``cover_up`` POST, a socket dying mid-``submit``) are not covered.  The GUI's
    contract is that only ``BiliUploadError`` ever reaches it, so this is the last
    net; nothing else in this module is allowed to leak a foreign exception type.
    """

    def __init__(self, stage: str, error: type[BiliUploadError] = UploadFailedError) -> None:
        self._stage = stage
        self._error = error

    def __enter__(self) -> "_translated":
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> bool:
        if exc is None or isinstance(exc, BiliUploadError):
            return False
        if isinstance(exc, (requests.RequestException, aiohttp.ClientError, TimeoutError)):
            raise NetworkError(detail=_safe(f"{self._stage}：{type(exc).__name__}: {exc}")) from exc
        if isinstance(exc, Exception):
            raise self._error(_safe(f"{self._stage}：{type(exc).__name__}: {exc}")) from exc
        return False  # KeyboardInterrupt / SystemExit stay untouched


def _extract_ids(response: Mapping[str, Any] | Any) -> tuple[str, int | None]:
    """Pull ``bvid`` / ``aid`` out of an accepted submit response.

    ``BiliBiliClient.submit`` has already raised for any non-zero ``code``, so the
    only shape left is ``{"code": 0, "data": {"aid": ..., "bvid": "..."}}``.  A
    response that is accepted but carries no ids is still a successful submission
    -- the archive exists -- so this returns empty values instead of raising.
    """
    data = response.get("data") if isinstance(response, Mapping) else None
    if not isinstance(data, Mapping):
        logger.warning("[upload] 提交成功但返回中没有稿件编号。")
        return "", None
    return str(data.get("bvid") or ""), _as_int(data.get("aid"))


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
