"""Classified errors exposed by the bilibili upload core."""

from __future__ import annotations

import re
from enum import Enum


class RecoveryAction(str, Enum):
    REFRESH_CREDENTIAL = "refresh_credential"
    RETRY = "retry"
    EDIT_META = "edit_meta"
    CANCEL = "cancel"
    #: Issue a brand new qrcode and start the scan over.
    #:
    #: Not the same affordance as ``REFRESH_CREDENTIAL``: that one means "leave
    #: what you are doing and go log in", which is circular advice for a user who
    #: *is* on the login screen.  During the qrcode flow the only thing that can
    #: possibly help is a fresh code, and ``RETRY`` is wrong too -- replaying the
    #: same poll against a dead ``auth_code`` can never succeed.
    NEW_QRCODE = "new_qrcode"


class UploadErrorCode(str, Enum):
    NOT_LOGGED_IN = "not_logged_in"
    COOKIE_INVALID = "cookie_invalid"
    COOKIE_EXPIRED = "cookie_expired"
    CREDENTIAL_NOT_FOUND = "credential_not_found"
    VIDEO_NOT_FOUND = "video_not_found"
    VIDEO_UNREADABLE = "video_unreadable"
    TOOL_NOT_FOUND = "tool_not_found"
    COVER_FAILED = "cover_failed"
    PREUPLOAD_FAILED = "preupload_failed"
    CHUNK_UPLOAD_FAILED = "chunk_upload_failed"
    UPLOAD_INCOMPLETE = "upload_incomplete"
    SUBMIT_REJECTED = "submit_rejected"
    #: The submit request left this machine but its outcome never came back, so
    #: the archive may or may not exist.  Never retryable without a manual check.
    SUBMIT_AMBIGUOUS = "submit_ambiguous"
    TAG_INVALID = "tag_invalid"
    META_INVALID = "meta_invalid"
    NETWORK_ERROR = "network_error"
    RATE_LIMITED = "rate_limited"
    HTTP_ERROR = "http_error"
    CANCELLED = "cancelled"
    #: The credential that is live now is not the one the user confirmed the
    #: submission under.  Never retryable without a fresh confirmation.
    ACCOUNT_CHANGED = "account_changed"
    UPLOAD_FAILED = "upload_failed"
    #: A flow the member center simply does not offer on this login method.  Never
    #: retryable by construction -- see :class:`ArchiveAppendUnsupportedError`.
    NOT_SUPPORTED = "not_supported"
    #: The qrcode login flow itself failed, as opposed to an upload failing.
    LOGIN_FAILED = "login_failed"
    #: A season / section / episode / archive id the server does not know.
    RESOURCE_NOT_FOUND = "resource_not_found"
    #: Catch-all for a season-management call, the way ``UPLOAD_FAILED`` is the
    #: catch-all for an upload.
    SEASON_OP_FAILED = "season_op_failed"


class BiliUploadError(RuntimeError):
    """Base error with a stable machine-readable code for UI callers.

    Contract for every subclass, without exception:

    * ``message`` (what ``str(error)`` returns) is the **user-facing** text.  It is
      Chinese, stable, and describes the situation and the remedy in the user's
      terms.  It never carries an API code, an exception class name, a file path
      or any other diagnostic payload, so it stays identical for a whole class of
      failures and can be relied on by the UI.
    * ``detail`` is the **diagnostic** channel.  It may be English, may quote raw
      server text, and may be empty.  It exists for logs, bug reports and the
      "show details" affordance.

    Consequence for the UI: **both must be displayed** -- the message as the
    headline and the detail as expandable text.  Rendering only ``str(error)``
    throws away every actionable specific (which tag was rejected, which field
    was wrong, which code came back), and rendering only ``detail`` leaves the
    user with untranslated internals.
    """

    def __init__(
        self,
        code: UploadErrorCode,
        message: str,
        *,
        detail: str = "",
        recovery_actions: tuple[RecoveryAction, ...] = (),
        published_unknown: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.recovery_actions = recovery_actions
        #: ``True`` once the failure happened at or after the single non-idempotent
        #: call of the whole flow (``/x/vu/web/add``).  It says "the archive may
        #: already exist", never "it does" -- which is exactly the state that must
        #: not be answered with a silent retry.  ``UploadService.upload`` also sets
        #: it from the outside on any exception escaping after an accepted submit,
        #: so the flag travels on errors whose class knows nothing about it.
        self.published_unknown = published_unknown
        #: The bvid of the archive that may already exist, when one is known.  Empty
        #: string when the submit response never arrived (the usual case) -- the UI
        #: then has to send the user to the creator centre without a direct link.
        self.published_bvid: str = ""
        #: ``media_sink.models.UploadResume`` filled in by ``UploadService.upload``
        #: when the video had already finished uploading before this failure.  A
        #: caller that offers a retry passes it back so the retry skips the
        #: transfer; ``None`` means there is nothing to reuse.  Typed loosely on
        #: purpose -- ``errors`` must not import ``models``, which imports nothing
        #: at all by design.
        self.resume: object | None = None


class NotLoggedInError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.NOT_LOGGED_IN,
            "尚未登录 B 站账号，无法投稿。",
            detail=detail,
            recovery_actions=(RecoveryAction.REFRESH_CREDENTIAL, RecoveryAction.CANCEL),
        )


class CookieInvalidError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.COOKIE_INVALID,
            "保存的 Cookie 无法用于登录，请重新获取凭据。",
            detail=detail,
            recovery_actions=(RecoveryAction.REFRESH_CREDENTIAL, RecoveryAction.CANCEL),
        )


class CookieExpiredError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.COOKIE_EXPIRED,
            "登录状态已失效，请重新登录后再投稿。",
            detail=detail,
            recovery_actions=(RecoveryAction.REFRESH_CREDENTIAL, RecoveryAction.CANCEL),
        )


class CredentialNotFoundError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.CREDENTIAL_NOT_FOUND,
            "未找到投稿凭据文件，请先登录一次以生成凭据。",
            detail=detail,
            recovery_actions=(RecoveryAction.REFRESH_CREDENTIAL, RecoveryAction.CANCEL),
        )


class VideoNotFoundError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.VIDEO_NOT_FOUND,
            "待投稿的视频文件不存在。",
            detail=detail,
            recovery_actions=(RecoveryAction.EDIT_META, RecoveryAction.CANCEL),
        )


class VideoUnreadableError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.VIDEO_UNREADABLE,
            "无法读取视频文件，请检查文件是否被占用或权限是否足够。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class ToolNotFoundError(BiliUploadError):
    """A local helper executable (ffmpeg/ffprobe) required by the upload is missing.

    Split out of :class:`CoverFailedError` so the UI can say "install ffmpeg"
    instead of "try another cover image" -- the two have completely different
    remedies and only one of them is worth retrying.
    """

    def __init__(self, tool_name: str, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.TOOL_NOT_FOUND,
            f"未找到所需的本机程序：{tool_name}。请先在组件页安装或指定其路径。",
            detail=detail,
            recovery_actions=(RecoveryAction.CANCEL,),
        )


class CoverFailedError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.COVER_FAILED,
            "封面上传失败，可更换封面图片后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.EDIT_META, RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class PreuploadFailedError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.PREUPLOAD_FAILED,
            "上传线路协商失败，请稍后重试或更换上传线路。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class ChunkUploadFailedError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.CHUNK_UPLOAD_FAILED,
            "视频分片上传失败，请重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class UploadIncompleteError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.UPLOAD_INCOMPLETE,
            "视频未完整上传，服务端拒绝合并分片。请重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class SubmitRejectedError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.SUBMIT_REJECTED,
            "稿件提交被拒绝，请检查稿件信息后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.EDIT_META, RecoveryAction.CANCEL),
        )


class SubmitAmbiguousError(BiliUploadError):
    """The submit request was sent, but its outcome is unknown.

    Deliberately *not* a :class:`NetworkError`: both describe a transport failure,
    but only one of them is safe to retry.  ``/x/vu/web/add`` is the only
    non-idempotent call in the whole flow -- once the server has accepted it the
    archive exists, whether or not the response ever made it back.  Offering
    ``RETRY`` here is how a user ends up with two copies of the same video
    published, so ``recovery_actions`` carries no retry affordance at all and the
    message sends them to the creator centre first.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.SUBMIT_AMBIGUOUS,
            "稿件已提交，但没有收到 B 站的确认结果，无法判断是否已经发布。"
            "请先到 B 站创作中心核查是否已有这条稿件；确认没有之后再重新投稿。",
            detail=detail,
            recovery_actions=(RecoveryAction.CANCEL,),
            published_unknown=True,
        )


class TagInvalidError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.TAG_INVALID,
            "存在不被接受的标签，请修改后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.EDIT_META, RecoveryAction.CANCEL),
        )


class MetaInvalidError(BiliUploadError):
    """``detail`` carries the concrete problem list -- always show it.

    ``UploadService.upload`` passes the joined Chinese error list produced by
    ``validate_archive_meta`` as ``detail``; ``classify_bili_response`` passes the
    raw ``code``/``message`` pair.  Both are the only actionable part of this
    error, so a UI that renders ``str(error)`` alone tells the user nothing about
    which field to fix.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.META_INVALID,
            "稿件信息有误，请修改后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.EDIT_META, RecoveryAction.CANCEL),
        )


class NetworkError(BiliUploadError):
    """The user-facing text is fixed like every sibling's.

    It used to take ``message`` as its first parameter, so a positional call --
    the calling convention of every other error in this module -- would have
    written a diagnostic string straight into the user-facing text.  Both live
    call sites already passed ``detail=``, so the parameter only offered a way to
    break the contract.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.NETWORK_ERROR,
            "网络连接失败。请检查网络或代理设置。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class RateLimitedError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.RATE_LIMITED,
            "请求过于频繁，服务暂时限制了投稿。请稍后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class HttpError(BiliUploadError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.HTTP_ERROR,
            "服务器拒绝了投稿请求。请检查网络、代理或登录状态。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class CancelledError(BiliUploadError):
    def __init__(self) -> None:
        super().__init__(UploadErrorCode.CANCELLED, "投稿已取消。")


class AccountChangedError(BiliUploadError):
    """The live credential is no longer the one the submission was confirmed under.

    A queued task is confirmed against *an account*, not against "whatever
    credential happens to be installed when a slot frees up".  Importing another
    account (or re-importing the same one) between the confirmation and the start
    of the upload used to silently publish the archive under the new identity,
    because ``ensure_usable()`` simply re-reads the current credential file.

    Raised **before** anything irreversible happens, so nothing has been sent;
    the only correct recovery is for the user to look at the account panel and
    confirm the submission again.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.ACCOUNT_CHANGED,
            "投稿账号在确认之后发生了变化，为避免发到错误的账号，本次投稿已停止。"
            "请确认当前登录的账号后重新确认投稿。",
            detail=detail,
            recovery_actions=(RecoveryAction.REFRESH_CREDENTIAL, RecoveryAction.CANCEL),
        )


class UploadFailedError(BiliUploadError):
    """Catch-all for failures no other class describes.

    It is the fallback of ``classify_bili_response`` and the default of
    ``upload_service._translated``, so ``detail`` is the only place the original
    code / message / exception text survives.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.UPLOAD_FAILED,
            "投稿失败，请稍后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


class ArchiveAppendUnsupportedError(BiliUploadError):
    """Appending a part to a published archive is not reachable on a cookie login.

    Raised by ``media_sink.bili.archives.append_video_to_archive`` before any
    request goes out.  ``RETRY`` is deliberately absent from
    ``recovery_actions``: the flow needs an endpoint that does not exist for this
    authentication method, so a second attempt is guaranteed to fail in exactly
    the same way and offering the button would be a lie.  ``detail`` carries the
    upstream analysis of the gap (``archives.APPEND_UNSUPPORTED_DETAIL``) so a
    future port has the evidence trail without re-deriving it.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.NOT_SUPPORTED,
            "暂不支持向已发布稿件追加分 P。该功能需要读取稿件现有分 P 列表，"
            "而这一接口只对 App 端令牌开放，当前的 Cookie 登录方式无法调用。"
            "请在 B 站创作中心网页端手动追加。",
            detail=detail,
            recovery_actions=(RecoveryAction.CANCEL,),
        )


class LoginFailedError(BiliUploadError):
    """The qrcode login flow failed -- the user is logging in, not uploading.

    Exists so a failure during scan-to-log-in stops being reported as "投稿失败"
    to a user who has not asked to upload anything yet.  Note what this class is
    *not* for: an expired code and a user-initiated cancel are ordinary outcomes
    of the flow and are reported as ``QrcodeState.EXPIRED`` / ``CANCELLED``
    return values by ``media_sink.bili.qrcode_login``, never as exceptions.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.LOGIN_FAILED,
            "扫码登录失败，请重新生成二维码后再试。",
            detail=detail,
            recovery_actions=(RecoveryAction.NEW_QRCODE, RecoveryAction.CANCEL),
        )


class ResourceNotFoundError(BiliUploadError):
    """A season, section, episode or archive id the server does not recognise.

    Same recovery shape as :class:`VideoNotFoundError`, and for the same reason:
    the target of the request is gone, so retrying the identical request is
    pointless and the user has to pick a different target.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.RESOURCE_NOT_FOUND,
            "目标不存在或已被删除，请刷新后重新选择。",
            detail=detail,
            recovery_actions=(RecoveryAction.EDIT_META, RecoveryAction.CANCEL),
        )


class SeasonOperationFailedError(BiliUploadError):
    """Catch-all for a season-management call that no other class describes.

    The season endpoints are reached from the "管理合集" flows, which never touch
    an upload; falling back to :class:`UploadFailedError` there told the user
    their submission had failed when nothing had been submitted.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            UploadErrorCode.SEASON_OP_FAILED,
            "合集操作失败，请稍后重试。",
            detail=detail,
            recovery_actions=(RecoveryAction.RETRY, RecoveryAction.CANCEL),
        )


#: Numeric API codes actually observed in upstream ``bili_webup.py``.
#: ``-101`` is handled at bili_webup.py:721 (``submit_client``): upstream reacts by
#: re-running the password login and re-storing the credential, i.e. the session is
#: gone rather than the request being wrong.
_CODE_NOT_LOGGED_IN = -101
#: ``-400`` is documented at bili_webup.py:939 as the response for a malformed
#: request (missing season/section parameters), i.e. a payload problem.
_CODE_BAD_REQUEST = -400

#: Everything below is a message fallback: upstream only ever compares ``code`` with
#: ``0`` on the submit / cover / login paths (bili_webup.py:202, 306, 334, 357, 699,
#: 822, 847, 862, 898, 921, 965) and re-raises the raw text, so the concrete failure
#: codes never appear in the source and can only be recognised by their message.
_NOT_LOGGED_IN_TOKENS = ("未登录", "账号未登录", "not login", "not logged in")
_COOKIE_EXPIRED_TOKENS = ("登录状态失效", "登录已过期", "cookie 失效", "cookie失效", "csrf")
_RATE_LIMITED_TOKENS = ("频繁", "稍后再试", "too many requests", "rate limit", "请求过快")
#: ``tag`` is matched as a whole word, not a substring: a bare ``"tag" in text``
#: also fires on "vantage", "stage", "advantage" and would misreport an
#: unrelated English error as a tag problem.  CJK tokens need no boundary.
_TAG_TOKENS = ("标签",)
_TAG_WORD_RE = re.compile(r"\btags?\b")
_META_TOKENS = ("标题", "简介", "分区", "转载来源", "封面")

#: Message fragments that mean "the thing you addressed is gone".  Only used by
#: the contexts that address a server-side object by id (season / archive); the
#: upload context never sends one, so adding these there would only create ways
#: to misread an unrelated message.
_NOT_FOUND_TOKENS = (
    "不存在",
    "已删除",
    "已被删除",
    "找不到",
    "查无",
    "not found",
    "not exist",
    "no such",
)
#: The nouns bilibili uses for the objects a season / archive call addresses.
#: Matched only together with :data:`_INVALID_TOKENS`, so "小节 id 无效" is read as
#: a bad id while "小节标题过长" stays a metadata problem.
_RESOURCE_TOKENS = ("合集", "小节", "分p", "分 p", "剧集", "稿件", "season", "section", "episode")
_INVALID_TOKENS = ("无效", "非法", "invalid", "illegal")

#: Values accepted by ``classify_bili_response``'s ``context`` parameter.
#:
#: ``CONTEXT_UPLOAD`` is the default and reproduces, byte for byte, the mapping
#: this function had before contexts existed -- every pre-existing call site
#: (``bili/client.py``, ``upload_service.py``, ``bili/credential.py``,
#: ``bili/categories.py``) passes nothing and is therefore unaffected.
CONTEXT_UPLOAD = "upload"
CONTEXT_LOGIN = "login"
CONTEXT_SEASON = "season"
CONTEXT_ARCHIVE = "archive"


def _classify_shared(code: int, normalized: str, detail: str) -> BiliUploadError | None:
    """Checks whose meaning does not depend on what the user was doing.

    Authentication and rate limiting are properties of the session, not of the
    flow, so every context resolves them identically and in the original order.
    """
    if code == _CODE_NOT_LOGGED_IN:
        return CookieExpiredError(detail)
    if any(token in normalized for token in _NOT_LOGGED_IN_TOKENS):
        return NotLoggedInError(detail)
    if any(token in normalized for token in _COOKIE_EXPIRED_TOKENS):
        return CookieExpiredError(detail)
    if any(token in normalized for token in _RATE_LIMITED_TOKENS):
        return RateLimitedError(detail)
    return None


def _classify_upload(code: int, normalized: str, detail: str) -> BiliUploadError:
    """The original tail of ``classify_bili_response``, unchanged."""
    if any(token in normalized for token in _TAG_TOKENS) or _TAG_WORD_RE.search(normalized):
        return TagInvalidError(detail)
    if code == _CODE_BAD_REQUEST:
        return MetaInvalidError(detail)
    if any(token in normalized for token in _META_TOKENS):
        return MetaInvalidError(detail)
    return UploadFailedError(detail)


def _is_missing_resource(normalized: str) -> bool:
    if any(token in normalized for token in _NOT_FOUND_TOKENS):
        return True
    return any(token in normalized for token in _RESOURCE_TOKENS) and any(
        token in normalized for token in _INVALID_TOKENS
    )


def _classify_season(code: int, normalized: str, detail: str) -> BiliUploadError:
    """Season management: ids can be stale, and nothing is being submitted."""
    if _is_missing_resource(normalized):
        return ResourceNotFoundError(detail)
    if code == _CODE_BAD_REQUEST:
        # Upstream bili_webup.py:939 documents -400 as "a required season /
        # section parameter is missing", i.e. the payload, not the ids.
        return MetaInvalidError(detail)
    if any(token in normalized for token in _META_TOKENS):
        return MetaInvalidError(detail)
    return SeasonOperationFailedError(detail)


def _classify_archive(code: int, normalized: str, detail: str) -> BiliUploadError:
    """Archive listing / editing: the upload mapping plus a stale-id check.

    An archive is addressed by ``aid``, and the one it names can have been
    deleted between listing it and editing it.  Everything else about an archive
    edit *is* an upload -- same body, same field validation -- so the rest of the
    mapping is shared with :func:`_classify_upload` rather than duplicated.
    """
    if _is_missing_resource(normalized):
        return ResourceNotFoundError(detail)
    return _classify_upload(code, normalized, detail)


def classify_bili_response(
    code: int, message: str, context: str = CONTEXT_UPLOAD
) -> BiliUploadError:
    """Map a bilibili API ``code``/``message`` pair onto an actionable error.

    ``context`` says what the user was doing, because the same server ``code``
    means different things to them: a failure while scanning a qrcode is a login
    failure, not "投稿失败".  Pass one of :data:`CONTEXT_UPLOAD` (default),
    :data:`CONTEXT_LOGIN`, :data:`CONTEXT_SEASON` or :data:`CONTEXT_ARCHIVE`.

    Backwards compatibility is deliberate and load-bearing: the parameter is
    optional, and omitting it selects the upload mapping this function has always
    had, check for check and in the original order.  An unrecognised context
    string degrades to that same upload mapping rather than raising -- this
    function runs on a failure path and must never be the thing that fails.

    Unknown codes fall back to the context's catch-all (``UploadFailedError``,
    ``LoginFailedError`` or ``SeasonOperationFailedError``) with the original
    code and message preserved in ``detail`` so nothing is lost on the way to the
    UI.
    """
    detail = f"code={code}, message={message}"
    normalized = message.lower()

    if context == CONTEXT_LOGIN:
        # The auth checks of ``_classify_shared`` are meaningless here: the user
        # has no session yet, so "未登录" / ``-101`` is the premise of the flow
        # rather than a diagnosis, and telling them to "重新登录后再投稿" while
        # they are looking at a login qrcode is nonsense.  Rate limiting is the
        # one shared verdict that still holds, because it is a property of the
        # transport rather than of the session.
        if any(token in normalized for token in _RATE_LIMITED_TOKENS):
            return RateLimitedError(detail)
        return LoginFailedError(detail)

    shared = _classify_shared(code, normalized, detail)
    if shared is not None:
        return shared

    if context == CONTEXT_SEASON:
        return _classify_season(code, normalized, detail)
    if context == CONTEXT_ARCHIVE:
        return _classify_archive(code, normalized, detail)
    return _classify_upload(code, normalized, detail)
