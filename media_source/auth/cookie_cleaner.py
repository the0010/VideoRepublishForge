"""Minimize browser cookies before passing them to yt-dlp.

Cookie allowlist and cleaning flow adapted from FluentYTDL
(https://github.com/SakuraForgot/FluentYTDL, GPL-3.0), ``auth/cookie_cleaner.py``;
modified for this project. See THIRD_PARTY_LICENSES/FluentYTDL-notice.md.
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Mapping


class CookieCleaner:
    """Keep only the active cookies required for a YouTube session."""

    # 三处域口径必须一致：`auth_service._extract_browser` 按这三个域从浏览器提取，
    # `CookieSentinel._RELEVANT_DOMAINS` 按这三个域判定有效性。少了 googleapis.com
    # 会让「被提取、被算作有效」的 Cookie 在清洗时无条件消失，判定与写出的内容不是同一个集合。
    PLATFORM_DOMAINS = {
        "youtube": frozenset({"youtube.com", "google.com", "googleapis.com"}),
    }

    YOUTUBE_ALLOWED_NAMES = frozenset(
        {
            "SID",
            "HSID",
            "SSID",
            "APISID",
            "SAPISID",
            "__Secure-1PSID",
            "__Secure-3PSID",
            "__Secure-1PAPISID",
            "__Secure-3PAPISID",
            "__Secure-1PSIDCC",
            "__Secure-3PSIDCC",
            "SIDCC",
            "__Secure-1PSIDTS",
            "__Secure-3PSIDTS",
            "LOGIN_INFO",
            "YSC",
            "PREF",
            "VISITOR_INFO1_LIVE",
            "VISITOR_PRIVACY_METADATA",
            "NID",
        }
    )

    @classmethod
    def clean(
        cls,
        cookies: Iterable[Mapping[str, Any]],
        *,
        platform: str = "youtube",
        enabled: bool = True,
    ) -> list[dict[str, str]]:
        """Return active Netscape-compatible cookies with unnecessary data removed."""
        now = time.time()
        domains = cls.PLATFORM_DOMAINS.get(platform, frozenset())
        allowed_names = cls.YOUTUBE_ALLOWED_NAMES if platform == "youtube" else None
        cleaned: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()

        for cookie in cookies:
            domain = cls._text(cookie.get("domain"))
            path = cls._text(cookie.get("path")) or "/"
            name = cls._text(cookie.get("name"))
            value = cls._text(cookie.get("value"))
            expires = cls.normalize_expiry(cookie.get("expires"))
            if not domain or not name or not value or (expires and expires <= now):
                continue
            if enabled and domains and not cls._is_allowed_domain(domain, domains):
                continue
            if enabled and allowed_names is not None and name not in allowed_names:
                continue
            key = (domain.lower(), path, name)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(
                {
                    "domain": domain,
                    "flag": cls._flag(cookie.get("flag"), domain),
                    "path": path,
                    "secure": cls._secure(cookie.get("secure")),
                    "expires": str(int(expires)),
                    "name": name,
                    "value": value,
                }
            )
        return cleaned

    @staticmethod
    def normalize_expiry(value: Any) -> float:
        """Normalize browser millisecond expiry timestamps to Unix seconds."""
        try:
            expiry = float(value or 0)
        except (TypeError, ValueError):
            return 0
        return expiry / 1000 if expiry > 100_000_000_000 else max(0, expiry)

    @staticmethod
    def _is_allowed_domain(domain: str, allowed: frozenset[str]) -> bool:
        normalized = domain.lstrip(".").lower()
        return any(normalized == item or normalized.endswith(f".{item}") for item in allowed)

    @staticmethod
    def _text(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    @staticmethod
    def _flag(value: Any, domain: str) -> str:
        if isinstance(value, str) and value.upper() in {"TRUE", "FALSE"}:
            return value.upper()
        return "TRUE" if domain.startswith(".") else "FALSE"

    @staticmethod
    def _secure(value: Any) -> str:
        if isinstance(value, str):
            return "TRUE" if value.upper() == "TRUE" else "FALSE"
        return "TRUE" if bool(value) else "FALSE"
