"""Single authentication decision point for parsers and downloads.

Cookie source enum adapted from FluentYTDL
(https://github.com/SakuraForgot/FluentYTDL, GPL-3.0), ``auth/auth_service.py``;
modified for this project. See THIRD_PARTY_LICENSES/FluentYTDL-notice.md.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.redaction import redact_text

from ..errors import MediaSourceError, RecoveryAction
from ..models import OnlineVideoSettings
from .cookie_sentinel import CookieSentinel, CookieStatus


class AuthSource(str, Enum):
    NONE = "none"
    EDGE = "edge"
    CHROME = "chrome"
    CHROMIUM = "chromium"
    BRAVE = "brave"
    OPERA = "opera"
    OPERA_GX = "opera_gx"
    VIVALDI = "vivaldi"
    ARC = "arc"
    FIREFOX = "firefox"
    LIBREWOLF = "librewolf"
    FILE = "file"


BROWSER_SOURCES = frozenset(
    {
        AuthSource.EDGE,
        AuthSource.CHROME,
        AuthSource.CHROMIUM,
        AuthSource.BRAVE,
        AuthSource.OPERA,
        AuthSource.OPERA_GX,
        AuthSource.VIVALDI,
        AuthSource.ARC,
        AuthSource.FIREFOX,
        AuthSource.LIBREWOLF,
    }
)
CHROMIUM_SOURCES = BROWSER_SOURCES - {AuthSource.FIREFOX, AuthSource.LIBREWOLF}


@dataclass(frozen=True, slots=True)
class CookieCredential:
    path: Path | None
    source: str
    status: CookieStatus | None


class AuthService:
    """Refresh a selected source into one managed, non-sensitive cookie file."""

    def __init__(self, settings: OnlineVideoSettings, sentinel: CookieSentinel | None = None) -> None:
        self.settings = settings
        self.sentinel = sentinel or CookieSentinel()
        self.sentinel.cleaning_enabled = settings.cookie_cleaning_enabled
        # RLock: resolve_cookie() calls self.refresh() internally, so the same
        # thread must be able to re-enter while concurrent downloads share this service.
        self._lock = threading.RLock()

    @property
    def source(self) -> AuthSource:
        try:
            source = AuthSource(self.settings.auth_source)
        except ValueError:
            return AuthSource.FILE if self.settings.cookies_path else AuthSource.NONE
        return AuthSource.FILE if source is AuthSource.NONE and self.settings.cookies_path else source

    def resolve_cookie(self, *, use_cookies: bool = True) -> CookieCredential:
        if not use_cookies:
            return CookieCredential(None, "disabled", None)
        if self.source is AuthSource.NONE:
            return CookieCredential(None, "disabled", None)
        with self._lock:
            managed = self.sentinel.inspect()
            if not managed.valid and self.settings.auth_auto_refresh and self.source in BROWSER_SOURCES | {AuthSource.FILE}:
                self.refresh()
                managed = self.sentinel.inspect()
            if managed.valid:
                managed = self.sentinel.clean_managed_cookie()
                return CookieCredential(self.sentinel.cookies_path, managed.source, managed)
            return CookieCredential(None, "none", managed)

    def managed_cookie_status(self) -> CookieStatus:
        return self.sentinel.inspect()

    def refresh(self) -> CookieStatus:
        """Explicitly refresh the configured source without exposing cookie values."""
        with self._lock:
            if self.source is AuthSource.NONE:
                return self.sentinel.inspect()
            if self.source is AuthSource.FILE:
                path = self.settings.auth_file_path or self.settings.cookies_path
                return self.sentinel.install_from_file(path, source=AuthSource.FILE.value) if path else self.sentinel.inspect()
            return self._refresh_browser(self.source)

    def _refresh_browser(self, source: AuthSource) -> CookieStatus:
        # 每个失败分支都必须把真实原因带出去：过去三条截然不同的失败
        # （rookiepy 未安装 / Cookie 库被占用 / 提权被拒）在 UI 上都只呈现为
        # 一句「Cookie file does not exist.」，用户没有任何可操作信息。
        try:
            cookies = self._extract_browser(source)
        except PermissionError as error:
            if source not in CHROMIUM_SOURCES:
                return self._failed_refresh(str(error))
            from .uac_refresh import UacCookieRefresher

            result = UacCookieRefresher(self.sentinel).refresh_browser(source.value)
            if result.success:
                return self.sentinel.inspect()
            return self._failed_refresh(result.reason or "Elevated cookie refresh failed.")
        except Exception as error:
            return self._failed_refresh(f"{type(error).__name__}: {error}")
        return self.sentinel.install_browser_cookies(cookies, source=source.value)

    def _failed_refresh(self, reason: str) -> CookieStatus:
        """Keep the inspected state but replace its reason with the real cause."""
        status = self.sentinel.inspect()
        if status.valid:
            return status
        return replace(status, reason=redact_text(reason).strip() or status.reason)

    @staticmethod
    def _extract_browser(source: AuthSource) -> Iterable[Mapping[str, Any]]:
        try:
            import rookiepy
        except ImportError as error:
            raise RuntimeError("rookiepy is required to import browser cookies.") from error
        extractor = getattr(rookiepy, source.value, None)
        if extractor is None:
            raise RuntimeError(f"rookiepy does not support {source.value}.")
        try:
            cookies = extractor(["youtube.com", "google.com", "googleapis.com"])
        except Exception as error:
            message = str(error).lower()
            if source in CHROMIUM_SOURCES and any(token in message for token in ("admin", "appbound", "v130", "decrypt")):
                raise PermissionError("Chromium cookie extraction requires elevation.") from error
            raise
        return [dict(cookie) if isinstance(cookie, Mapping) else vars(cookie) for cookie in cookies]

    def import_manual_cookie(self, path: str | Path) -> CookieStatus:
        with self._lock:
            return self.sentinel.install_from_file(path, source=AuthSource.FILE.value)

    @staticmethod
    def recovery_actions(error: MediaSourceError) -> tuple[RecoveryAction, ...]:
        return error.recovery_actions
