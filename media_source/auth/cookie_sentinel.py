"""Managed Netscape cookie storage without retaining cookie data in metadata.

Status handling and metadata fields partly adapted from FluentYTDL
(https://github.com/SakuraForgot/FluentYTDL, GPL-3.0), ``auth/cookie_sentinel.py``;
modified for this project. See THIRD_PARTY_LICENSES/FluentYTDL-notice.md.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from subforge_app.local_data_paths import online_video_state_dir

from .cookie_cleaner import CookieCleaner


@dataclass(frozen=True, slots=True)
class CookieStatus:
    path: Path
    source: str
    valid: bool
    state: str
    cookie_count: int = 0
    expires_at: float | None = None
    updated_at: str = ""
    reason: str = ""


class CookieSentinel:
    """Own a single validated cookie file and a non-sensitive metadata sidecar."""

    _RELEVANT_DOMAINS = ("youtube.com", "google.com", "googleapis.com")
    _REQUIRED_YOUTUBE_COOKIES = frozenset({"SID", "HSID", "SSID", "SAPISID", "APISID"})

    def __init__(self, app_root: str | Path | None = None) -> None:
        root = Path(app_root) if app_root else Path(__file__).resolve().parents[2]
        self.state_dir = online_video_state_dir(root)
        self.cookies_path = self.state_dir / "cookies.txt"
        self.metadata_path = self.state_dir / "cookies.meta.json"
        self.cleaning_enabled = True

    def inspect(self, path: str | Path | None = None, *, source: str = "") -> CookieStatus:
        cookie_path = Path(path) if path else self.cookies_path
        metadata = self._read_metadata() if cookie_path == self.cookies_path else {}
        effective_source = source or self._text(metadata.get("source")) or "unknown"
        try:
            text = cookie_path.read_text(encoding="utf-8-sig")
        except OSError:
            return CookieStatus(cookie_path, effective_source, False, "missing", reason="Cookie file does not exist.")
        return self._inspect_parsed(text, cookie_path, effective_source, metadata)

    def _inspect_parsed(
        self,
        text: str,
        cookie_path: Path,
        effective_source: str,
        metadata: Mapping[str, Any],
    ) -> CookieStatus:
        """Judge cookie text without requiring it to exist on disk.

        校验用的临时文件（`.cookie-validation.txt` / `.cookie-cleaning-validation.txt`）
        写的是完整可用的明文会话 Cookie，且没有 `_install_text` 的 `chmod 0600`；
        `finally` 覆盖异常但不覆盖进程被强杀，残片没有任何清扫路径。校验本身
        不需要落盘，这里把判定逻辑从「读文件」里独立出来。
        """
        parsed, reason = self._parse_netscape(text)
        if not parsed:
            return CookieStatus(cookie_path, effective_source, False, "invalid", reason=reason)
        relevant = [cookie for cookie in parsed if self._is_relevant_domain(cookie[0])]
        if not relevant:
            return CookieStatus(
                cookie_path,
                effective_source,
                False,
                "invalid",
                cookie_count=len(parsed),
                reason="Cookie file has no YouTube or Google cookie.",
            )
        now = time.time()
        active = [cookie for cookie in relevant if cookie[4] == 0 or cookie[4] > now]
        expiries = [cookie[4] for cookie in active if cookie[4] > 0]
        if not active:
            return CookieStatus(
                cookie_path,
                effective_source,
                False,
                "expired",
                cookie_count=len(parsed),
                expires_at=min((cookie[4] for cookie in relevant if cookie[4] > 0), default=None),
                reason="All YouTube or Google cookies are expired.",
            )
        names = {cookie[3] for cookie in active}
        missing = self._REQUIRED_YOUTUBE_COOKIES - names
        if missing:
            return CookieStatus(
                cookie_path,
                effective_source,
                False,
                "incomplete",
                cookie_count=len(parsed),
                expires_at=min(expiries, default=None),
                reason=f"Cookie file is missing required YouTube cookies: {', '.join(sorted(missing))}.",
                updated_at=self._text(metadata.get("extracted_at")),
            )
        return CookieStatus(
            cookie_path,
            effective_source,
            True,
            "valid",
            cookie_count=len(parsed),
            expires_at=min(expiries, default=None),
            updated_at=self._text(metadata.get("extracted_at")),
        )

    def install_from_file(self, source_path: str | Path, *, source: str) -> CookieStatus:
        """Atomically replace managed cookies only after full validation succeeds."""
        candidate = Path(source_path)
        status = self.inspect(candidate, source=source)
        if not status.valid:
            return status
        try:
            text = candidate.read_text(encoding="utf-8-sig")
        except OSError:
            return CookieStatus(candidate, source, False, "missing", reason="Cookie file does not exist.")
        cleaned = self._clean_text(text)
        cleaned_status = self._inspect_text(cleaned, candidate, source)
        if not cleaned_status.valid:
            return cleaned_status
        self._install_text(
            cleaned,
            source=source,
            cookie_count=cleaned_status.cookie_count,
            expires_at=cleaned_status.expires_at,
        )
        return self.inspect()

    def install_browser_cookies(self, cookies: Iterable[Mapping[str, Any]], *, source: str) -> CookieStatus:
        """Persist browser cookies as Netscape text after validating the generated file."""
        rows: list[str] = ["# Netscape HTTP Cookie File"]
        seen: set[tuple[str, str, str]] = set()
        for cookie in cookies:
            name = self._text(cookie.get("name"))
            value = self._text(cookie.get("value"))
            domain = self._text(cookie.get("domain")).lstrip(".").lower()
            path = self._text(cookie.get("path")) or "/"
            if not name or not value or not domain:
                continue
            key = (domain, path, name)
            if key in seen:
                continue
            seen.add(key)
            expiry = self._expiry(cookie.get("expires") or cookie.get("expiry"))
            rows.append(
                "\t".join(
                    (
                        f".{domain}",
                        "TRUE",
                        path,
                        "TRUE" if bool(cookie.get("secure", True)) else "FALSE",
                        str(expiry),
                        name,
                        value,
                    )
                )
            )
        text = "\n".join(rows) + "\n"
        cleaned = self._clean_text(text)
        parsed, reason = self._parse_netscape(cleaned)
        if not parsed:
            return CookieStatus(self.cookies_path, source, False, "invalid", reason=reason or "No relevant browser cookies.")
        status = self._inspect_parsed(cleaned, self.cookies_path, source or "unknown", {})
        if not status.valid:
            return CookieStatus(self.cookies_path, source, False, status.state, status.cookie_count, status.expires_at, status.updated_at, status.reason)
        self._install_text(cleaned, source=source, cookie_count=status.cookie_count, expires_at=status.expires_at)
        return self.inspect()

    def _clean_text(self, text: str) -> str:
        """Keep only active, minimal YouTube cookies in Netscape format."""
        rows = ["# Netscape HTTP Cookie File"]
        cookies: list[dict[str, str]] = []
        for line in text.splitlines():
            normalized = line.replace("#HttpOnly_", "", 1) if line.startswith("#HttpOnly_") else line
            fields = normalized.split("\t")
            if len(fields) != 7:
                continue
            domain, flag, path, secure, expires, name, value = fields
            cookies.append(
                {
                    "domain": domain,
                    "flag": flag,
                    "path": path,
                    "secure": secure,
                    "expires": expires,
                    "name": name,
                    "value": value,
                }
            )
        for cookie in CookieCleaner.clean(cookies, enabled=self.cleaning_enabled):
            rows.append(
                "\t".join(
                    (
                        cookie["domain"],
                        cookie["flag"],
                        cookie["path"],
                        cookie["secure"],
                        cookie["expires"],
                        cookie["name"],
                        cookie["value"],
                    )
                )
            )
        return "\n".join(rows) + "\n"

    def clean_managed_cookie(self) -> CookieStatus:
        """Apply the current compliance policy to an existing managed cookie file."""
        status = self.inspect()
        if not status.valid or not self.cleaning_enabled:
            return status
        try:
            original = self.cookies_path.read_text(encoding="utf-8-sig")
        except OSError:
            return status
        cleaned = self._clean_text(original)
        if cleaned == original:
            return status
        cleaned_status = self._inspect_text(cleaned, self.cookies_path, status.source)
        if not cleaned_status.valid:
            return status
        self._install_text(
            cleaned,
            source=status.source,
            cookie_count=cleaned_status.cookie_count,
            expires_at=cleaned_status.expires_at,
        )
        return self.inspect()

    def _install_text(self, text: str, *, source: str, cookie_count: int, expires_at: float | None) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        cookie_tmp = self.cookies_path.with_suffix(".tmp")
        metadata_tmp = self.metadata_path.with_suffix(".tmp")
        cookie_tmp.write_text(text, encoding="utf-8", newline="\n")
        try:
            os.chmod(cookie_tmp, 0o600)
        except OSError:
            pass
        metadata_tmp.write_text(
            json.dumps(
                {
                    "source": source,
                    "extracted_at": datetime.now(timezone.utc).isoformat(),
                    "cookie_count": cookie_count,
                    "expires_at": expires_at,
                },
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
        os.replace(cookie_tmp, self.cookies_path)
        os.replace(metadata_tmp, self.metadata_path)

    def _read_metadata(self) -> Mapping[str, Any]:
        try:
            metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return metadata if isinstance(metadata, Mapping) else {}

    @classmethod
    def _parse_netscape(cls, text: str) -> tuple[list[tuple[str, str, str, str, float, str]], str]:
        """Parse leniently: one stray line must not void an otherwise usable file.

        过去任意一行不合规就整文件作废，而且不报行号——手工加的说明行、某些扩展
        写的尾注都会让其余全部合法 Cookie 一起被丢掉，用户也无从修。口径改为与
        `YtDlpRunner._is_netscape_cookie_file` 一致：跳过不合规行，只有一条有效
        Cookie 都没有时才判失败，并报出第一处不合规的行号。
        """
        has_header = False
        parsed: list[tuple[str, str, str, str, float, str]] = []
        first_bad_line = 0
        for number, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not has_header and stripped.startswith("#") and "cookie file" in stripped.lower():
                has_header = True
                continue
            if not stripped:
                continue
            if stripped.startswith("#HttpOnly_"):
                line = line.replace("#HttpOnly_", "", 1)
            elif stripped.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) != 7:
                first_bad_line = first_bad_line or number
                continue
            domain, _include_subdomains, path, secure, expires, name, _value = fields
            if not domain or not path or secure not in {"TRUE", "FALSE"} or not name:
                first_bad_line = first_bad_line or number
                continue
            try:
                expiry = CookieCleaner.normalize_expiry(float(expires))
            except (TypeError, ValueError):
                first_bad_line = first_bad_line or number
                continue
            parsed.append((domain, path, secure, name, expiry, ""))
        if not has_header:
            return [], "Cookie file is missing the Netscape header."
        if not parsed:
            if first_bad_line:
                return [], f"Cookie file is not Netscape format (line {first_bad_line})."
            return [], "Cookie file contains no cookies."
        return parsed, ""

    @classmethod
    def _is_relevant_domain(cls, domain: str) -> bool:
        normalized = domain.lstrip(".").lower()
        return any(normalized == suffix or normalized.endswith(f".{suffix}") for suffix in cls._RELEVANT_DOMAINS)

    @staticmethod
    def _text(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    @staticmethod
    def _expiry(value: Any) -> int:
        return int(CookieCleaner.normalize_expiry(value))

    def _inspect_text(self, text: str, path: Path, source: str) -> CookieStatus:
        return self._inspect_parsed(text, path, source or "unknown", {})
