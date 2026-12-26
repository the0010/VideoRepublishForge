"""Classified errors exposed by the online-video core."""

from __future__ import annotations

import errno
import re
from enum import Enum


class RecoveryAction(str, Enum):
    RETRY_WITHOUT_COOKIES = "retry_without_cookies"
    REFRESH_COOKIES = "refresh_cookies"
    REPARSE_MEDIA = "reparse_media"
    CANCEL = "cancel"


class ErrorCode(str, Enum):
    EXECUTABLE_NOT_FOUND = "executable_not_found"
    URL_INVALID = "url_invalid"
    URL_UNSUPPORTED = "url_unsupported"
    PARSE_FAILED = "parse_failed"
    EMPTY_JSON = "empty_json"
    INVALID_JSON = "invalid_json"
    NO_FORMATS = "no_formats"
    FORMAT_UNAVAILABLE = "format_unavailable"
    COOKIE_OR_LOGIN_REQUIRED = "cookie_or_login_required"
    ACCESS_DENIED = "access_denied"
    ROBOT_VERIFICATION = "robot_verification"
    COOKIE_HEADER_TOO_LARGE = "cookie_header_too_large"
    NETWORK_ERROR = "network_error"
    RATE_LIMITED = "rate_limited"
    HTTP_ERROR = "http_error"
    GEO_RESTRICTED = "geo_restricted"
    FFMPEG_NOT_FOUND = "ffmpeg_not_found"
    DISK_FULL = "disk_full"
    FILE_LOCKED = "file_locked"
    PERMISSION_DENIED = "permission_denied"
    PATH_TOO_LONG = "path_too_long"
    FILE_EXISTS = "file_exists"
    FILE_SYSTEM_ERROR = "file_system_error"
    DOWNLOAD_INTERRUPTED = "download_interrupted"
    CANCELLED = "cancelled"
    DOWNLOAD_FAILED = "download_failed"
    VALIDATION_FAILED = "validation_failed"


class MediaSourceError(RuntimeError):
    """Base error with a stable machine-readable code for UI callers."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        detail: str = "",
        can_retry_without_cookies: bool = False,
        recovery_actions: tuple[RecoveryAction, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.can_retry_without_cookies = can_retry_without_cookies
        self.recovery_actions = recovery_actions


class ExecutableNotFoundError(MediaSourceError):
    def __init__(self, tool_name: str) -> None:
        super().__init__(
            ErrorCode.EXECUTABLE_NOT_FOUND,
            f"Required executable was not found: {tool_name}",
        )


class InvalidUrlError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(ErrorCode.URL_INVALID, "The URL is invalid.", detail=detail)


class UnsupportedUrlError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(ErrorCode.URL_UNSUPPORTED, "The URL is not a supported single video.", detail=detail)


class ParseFailedError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.PARSE_FAILED,
            "视频格式解析失败。请刷新 Cookie 后重试，或尝试无 Cookie 解析。",
            detail=detail,
        )


class EmptyJsonError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(ErrorCode.EMPTY_JSON, "yt-dlp returned empty metadata JSON.", detail=detail)


class InvalidJsonError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(ErrorCode.INVALID_JSON, "yt-dlp returned invalid metadata JSON.", detail=detail)


class NoFormatsError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(ErrorCode.NO_FORMATS, "No usable media formats were found.", detail=detail)


class FormatUnavailableError(MediaSourceError):
    """The selected streams disappeared between metadata parsing and download."""

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.FORMAT_UNAVAILABLE,
            "所选音视频流已不可用。请重新解析后选择当前可用的格式。",
            detail=detail,
            recovery_actions=(RecoveryAction.REPARSE_MEDIA, RecoveryAction.CANCEL),
        )


class CookieOrLoginRequiredError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.COOKIE_OR_LOGIN_REQUIRED,
            "Authentication failed. Retry is available without the configured cookies file.",
            detail=detail,
            can_retry_without_cookies=True,
            recovery_actions=(
                RecoveryAction.RETRY_WITHOUT_COOKIES,
                RecoveryAction.REFRESH_COOKIES,
                RecoveryAction.CANCEL,
            ),
        )


class AccessDeniedError(MediaSourceError):
    """凭据不足（私享 / 会员专属），不是会话失效。

    这类失败与「Cookie 过期」方向相反：唯一出路是补一份有权限的 Cookie，
    去掉 Cookie 只会让本来还有希望的请求彻底没戏，还多消耗一次 bot 检测配额。
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.ACCESS_DENIED,
            "该内容仅限有权限的账号访问（私享视频或会员专属）。请换用有访问权限的 Cookie 后重试。",
            detail=detail,
            can_retry_without_cookies=False,
            recovery_actions=(
                RecoveryAction.REFRESH_COOKIES,
                RecoveryAction.CANCEL,
            ),
        )


class RobotVerificationError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.ROBOT_VERIFICATION,
            "The site requested bot verification. Retry is available without the configured cookies file.",
            detail=detail,
            can_retry_without_cookies=True,
            recovery_actions=(
                RecoveryAction.RETRY_WITHOUT_COOKIES,
                RecoveryAction.REFRESH_COOKIES,
                RecoveryAction.CANCEL,
            ),
        )


class CookieHeaderTooLargeError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.COOKIE_HEADER_TOO_LARGE,
            "Cookie 请求头过大。已启用 Cookie 合规清洗；请刷新 Cookie 后重试，或暂时无 Cookie 解析。",
            detail=detail,
            can_retry_without_cookies=True,
            recovery_actions=(
                RecoveryAction.RETRY_WITHOUT_COOKIES,
                RecoveryAction.REFRESH_COOKIES,
                RecoveryAction.CANCEL,
            ),
        )


class CancelledError(MediaSourceError):
    def __init__(self) -> None:
        super().__init__(ErrorCode.CANCELLED, "The yt-dlp operation was cancelled.")


class DownloadFailedError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.DOWNLOAD_FAILED,
            detail or "yt-dlp download failed.",
            detail=detail,
        )


class NetworkError(MediaSourceError):
    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(ErrorCode.NETWORK_ERROR, message, detail=detail)


class RateLimitedError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.RATE_LIMITED,
            "请求频率过高，服务暂时限制了访问。请稍后重试或更换代理节点。",
            detail=detail,
        )


class HttpError(MediaSourceError):
    def __init__(self, detail: str = "", *, recovery_actions: tuple[RecoveryAction, ...] = ()) -> None:
        message = "服务器拒绝了下载请求。请检查网络、代理或登录状态。"
        if recovery_actions:
            message += "链接可能已过期，可重新解析后继续下载（已下载部分会保留）。"
        super().__init__(
            ErrorCode.HTTP_ERROR,
            message,
            detail=detail,
            recovery_actions=recovery_actions,
        )


class GeoRestrictedError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.GEO_RESTRICTED,
            "该内容受地区限制，当前网络无法访问。",
            detail=detail,
        )


class FfmpegNotFoundError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.FFMPEG_NOT_FOUND,
            "缺少 FFmpeg，无法合并媒体或执行后处理。",
            detail=detail,
        )


class DiskFullError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.DISK_FULL,
            "磁盘空间不足，无法完成本地文件操作。请释放空间后重试。",
            detail=detail,
        )


class FileSystemError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.FILE_SYSTEM_ERROR,
            "本地文件操作失败。请检查磁盘、路径和目录状态后重试。",
            detail=detail,
        )


class FileLockedError(FileSystemError):
    def __init__(self, detail: str = "") -> None:
        MediaSourceError.__init__(
            self,
            ErrorCode.FILE_LOCKED,
            "本地文件正被其他程序占用。请关闭正在使用该文件的程序后重试。",
            detail=detail,
        )


class PermissionDeniedError(FileSystemError):
    def __init__(self, detail: str = "") -> None:
        MediaSourceError.__init__(
            self,
            ErrorCode.PERMISSION_DENIED,
            "本机无法访问所需文件。请检查相关文件或目录的权限后重试。",
            detail=detail,
        )


class PathTooLongError(FileSystemError):
    def __init__(self, detail: str = "") -> None:
        MediaSourceError.__init__(
            self,
            ErrorCode.PATH_TOO_LONG,
            "本地路径过长。请缩短相关文件名或选择更短的路径后重试。",
            detail=detail,
        )


class FileAlreadyExistsError(FileSystemError):
    def __init__(self, detail: str = "") -> None:
        MediaSourceError.__init__(
            self,
            ErrorCode.FILE_EXISTS,
            "本地文件操作遇到已存在的目标。请检查同名文件或正在使用该目录的程序。",
            detail=detail,
        )


class DownloadInterruptedError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.DOWNLOAD_INTERRUPTED,
            "下载连接意外中断，请重试。",
            detail=detail,
        )


class ValidationFailedError(MediaSourceError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(
            ErrorCode.VALIDATION_FAILED,
            detail or "Online video settings or selection is invalid.",
            detail=detail,
        )


class ValidationError(ValidationFailedError):
    """Validation-specific alias used when a downloaded artifact is unusable."""

    def __init__(self, detail: str = "") -> None:
        message = detail or "Downloaded media validation failed."
        MediaSourceError.__init__(self, ErrorCode.VALIDATION_FAILED, message, detail=detail)


#: 中文 Windows 上 yt-dlp 抛的是本地化 OSError 文本，WinError 数字仍可稳定分类。
#: 112/39 = 磁盘满，32/33 = 文件共享/锁冲突，183 = 目标已存在，206 = 路径过长。
_WINERROR_RE = re.compile(r"\bwinerror\s*(?:=|:)?\s*(\d+)\b", re.IGNORECASE)
_ERRNO_RE = re.compile(r"\berrno\s*(?:=|:)?\s*(\d+)\b", re.IGNORECASE)
_DISK_FULL_TOKENS = (
    "no space left on device",
    "disk quota exceeded",
    "disk full",
    "disk is full",
    "磁盘空间不足",
    "磁盘已满",
)
_FILE_LOCKED_TOKENS = (
    "sharing violation",
    "file is locked",
    "file locked",
    "being used by another process",
    "resource busy",
    "另一个程序正在使用此文件",
    "已锁定文件的一部分",
    "文件被占用",
)
_PERMISSION_TOKENS = (
    "access is denied",
    "拒绝访问",
    "权限不足",
    "没有权限",
)
_PATH_TOO_LONG_TOKENS = (
    "file name too long",
    "filename too long",
    "path too long",
    "文件名或扩展名太长",
    "路径太长",
)
_FILE_EXISTS_CONTEXT_TOKENS = (
    "unable to create file",
    "cannot create file",
    "destination exists",
    "file exists",
    "already exists",
    "目标文件已存在",
    "目标已存在",
    "已存在",
)
_FILE_OPERATION_CONTEXT_TOKENS = (
    "write",
    "open for writing",
    "open file",
    "opening file",
    "create file",
    "create directory",
    "copy file",
    "rename file",
    "move file",
    "output file",
    "saving to",
    "写入",
    "打开文件",
    "创建目录",
    "创建文件",
    "复制文件",
    "重命名文件",
    "移动文件",
)
_NETWORK_TOKENS = (
    "connection reset by peer",
    "connection refused",
    "connection timed out",
    "read timed out",
    "timed out",
    "getaddrinfo failed",
    "name or service not known",
    "proxyerror",
    "cannot connect to proxy",
)
#: 权限不足（而非会话失效）的判据，恢复方向与「无 Cookie 重试」相反。
_ACCESS_DENIED_TOKENS = ("members-only", "private video")
_COOKIE_TOKENS = ("sign in", "login required", "cookies")


def classify_os_error(error: OSError, *, operation: str = "") -> MediaSourceError:
    """Map an operating-system file error to a useful download failure.

    Keep ``str(error)`` intact in ``detail``: callers can show a useful
    diagnostic while the stable code/message points the user toward a fix.
    """
    winerror = getattr(error, "winerror", None)
    error_number = getattr(error, "errno", None)
    original_detail = str(error)
    detail = f"{operation}: {original_detail}" if operation else original_detail
    classified = _classify_file_diagnostic(
        detail,
        winerror=winerror,
        error_number=error_number,
    )
    return classified or FileSystemError(detail)


def _classify_file_diagnostic(
    detail: str,
    *,
    winerror: int | None = None,
    error_number: int | None = None,
) -> MediaSourceError | None:
    normalized = detail.lower()
    if winerror is None:
        match = _WINERROR_RE.search(detail)
        winerror = int(match.group(1)) if match else None
    if error_number is None:
        match = _ERRNO_RE.search(detail)
        error_number = int(match.group(1)) if match else None
    has_file_context = any(token in normalized for token in _FILE_OPERATION_CONTEXT_TOKENS)

    disk_full_numbers = {getattr(errno, "ENOSPC", 28), getattr(errno, "EDQUOT", 122)}
    if winerror in {39, 112} or error_number in disk_full_numbers or any(
        token in normalized for token in _DISK_FULL_TOKENS
    ):
        return DiskFullError(detail)

    if winerror == 206 or error_number == getattr(errno, "ENAMETOOLONG", 36) or any(
        token in normalized for token in _PATH_TOO_LONG_TOKENS
    ):
        return PathTooLongError(detail)

    locked_numbers = {getattr(errno, "EBUSY", 16), getattr(errno, "ETXTBSY", 26)}
    if winerror in {32, 33} or error_number in locked_numbers or any(
        token in normalized for token in _FILE_LOCKED_TOKENS
    ):
        return FileLockedError(detail)

    file_exists_numbers = {getattr(errno, "EEXIST", 17)}
    if winerror == 183 or error_number in file_exists_numbers or (
        has_file_context
        and any(token in normalized for token in _FILE_EXISTS_CONTEXT_TOKENS)
    ):
        return FileAlreadyExistsError(detail)

    permission_numbers = {getattr(errno, "EACCES", 13), getattr(errno, "EPERM", 1)}
    if (
        winerror == 5
        or error_number in permission_numbers
        or "permission denied" in normalized
        or (
            has_file_context
            and any(token in normalized for token in _PERMISSION_TOKENS)
        )
    ):
        return PermissionDeniedError(detail)
    return None


def classify_yt_dlp_error(summary: str, *, download: bool = False) -> MediaSourceError:
    """Convert stable yt-dlp diagnostic text into a caller-actionable error."""
    normalized = summary.lower()
    if download and "requested format is not available" in normalized:
        return FormatUnavailableError(summary)
    if any(token in normalized for token in ("no video formats found", "no formats found", "no video results")):
        return NoFormatsError(summary)
    if "http error 413" in normalized or "request entity too large" in normalized:
        return CookieHeaderTooLargeError(summary)
    if any(token in normalized for token in ("not a bot", "bot check", "po token", "potoken")):
        return RobotVerificationError(summary)
    # 基础设施类失败（网络/磁盘/文件系统）必须先于凭据类判定：摘要里只要恰好带一句
    # "cookies file was used"，一次 DNS 失败就会被 cookie 分支抢走并给出错误的恢复动作。
    file_error = _classify_file_diagnostic(summary)
    infrastructure_failure = file_error is not None or any(
        token in normalized for token in _NETWORK_TOKENS
    )
    if not infrastructure_failure:
        if any(token in normalized for token in _ACCESS_DENIED_TOKENS):
            return AccessDeniedError(summary)
        if any(token in normalized for token in _COOKIE_TOKENS):
            return CookieOrLoginRequiredError(summary)
    if any(token in normalized for token in ("unsupported url", "not a valid url", "invalid url")):
        return UnsupportedUrlError(summary)
    if any(token in normalized for token in ("ffprobe/ffmpeg not found", "ffmpeg isn't installed")):
        return FfmpegNotFoundError(summary)
    if file_error is not None:
        return file_error
    if any(token in normalized for token in ("incompleteread", "contenttooshorterror")):
        return DownloadInterruptedError(summary)
    if any(token in normalized for token in ("http error 429", "too many requests")):
        return RateLimitedError(summary)
    if any(token in normalized for token in ("video unavailable in your country", "geo-restricted")):
        return GeoRestrictedError(summary)
    if any(token in normalized for token in _NETWORK_TOKENS):
        return NetworkError("网络连接失败。请检查网络或代理设置。", summary)
    if "http error 403" in normalized or "forbidden" in normalized:
        if download:
            return HttpError(summary, recovery_actions=(RecoveryAction.REPARSE_MEDIA, RecoveryAction.CANCEL))
        return HttpError(summary)
    return DownloadFailedError(summary) if download else ParseFailedError(summary)
