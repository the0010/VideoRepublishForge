"""Bilibili upload credential storage and three-way cookie adaptation.

Shape is derived from ``media_source/auth/cookie_sentinel.py``: one credential
file, atomic replace on write, and a best-effort ``chmod`` on it.  It differs in
one way that matters -- the strictly non-sensitive metadata lives *inside* the
credential file as a separate top-level key rather than in its own sidecar, so
cookies and the metadata describing them are installed by a single
``os.replace`` and cannot end up describing each other wrongly.  The old
two-file layout is still read; see :data:`CREDENTIAL_VERSION`.

Why this is a new class instead of reusing ``CookieSentinel``:
``CookieSentinel._RELEVANT_DOMAINS`` (cookie_sentinel.py:31) is hard-coded to the
YouTube/Google triple and ``_REQUIRED_YOUTUBE_COOKIES`` (:32) is a YouTube-only
required-key set. Widening either of them for bilibili would loosen the download
side's cookie validation semantics, which is a bigger risk than the duplication
saved. ``CookieSentinel._parse_netscape`` (:268) is also unusable here for a second
reason: it deliberately drops the cookie *value* (it returns ``""`` in the value
slot) because the download side only ever needs to hand a file path to yt-dlp,
whereas the upload side needs the values in memory.

Portions of the nested-cookie shape handled by :func:`normalize_cookies` are
derived from biliup (MIT, Copyright (c) 2019 ForgQi); see
``THIRD_PARTY_LICENSES/biliup-MIT.txt``. Upstream ``BiliBili.login_by_cookies``
(``biliup/plugins/bili_webup.py``:350-360) reads
``cookie['cookie_info']['cookies']`` as a list of ``{"name", "value"}`` mappings,
and ``load``/``store`` (:264, :273) persist that structure verbatim as JSON.
Local changes: the nested form is accepted on input but never used as the storage
format -- this module persists a flat ``name -> value`` mapping, adds required-key
validation, an atomic write, a non-sensitive sidecar, and redaction on every
diagnostic path (upstream logs and stores cookies unredacted).

安全性说明（明文落盘）：凭据文件是**明文** JSON。Windows 下 ``os.chmod`` 只能影响
只读位、无法表达 POSIX 0600，因此这里是「尽力而为」：真正的防线是 ``state/`` 目录
被根 ``.gitignore`` 整目录排除（``.gitignore``:38），另有 ``credential*.json`` 兜底
防止文件出现在 ``state/`` 之外时漏网。
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from core.atomic_replace import writable_replace_target
from core.redaction import redact_text

from ..errors import (
    BiliUploadError,
    CookieExpiredError,
    CookieInvalidError,
    CredentialNotFoundError,
)

logger = logging.getLogger(__name__)


#: The three cookies upstream actually needs: ``login_by_cookies`` reads
#: ``bili_jct`` for the CSRF token (bili_webup.py:355) and the session itself is
#: carried by ``SESSDATA``; ``DedeUserID`` identifies the account and is what the
#: sidecar is allowed to keep.
REQUIRED_COOKIE_KEYS = frozenset({"SESSDATA", "bili_jct", "DedeUserID"})

#: Domain filter handed to rookiepy. rookiepy matches a cookie host against these
#: suffixes, exactly like ``AuthService._extract_browser`` does for YouTube
#: (auth_service.py:140).
#:
#: 核实情况（如实记录）：``bilibili.com`` 是唯一被确认必需的域——``SESSDATA`` /
#: ``bili_jct`` / ``DedeUserID`` 全部由 ``passport.bilibili.com`` 写在
#: ``.bilibili.com`` 上，而 rookiepy 的域过滤是后缀匹配，``bilibili.com`` 已经覆盖
#: ``.bilibili.com`` 与 ``passport.bilibili.com``。``biligame.com`` / ``bigfun.cn``
#: 是 B 站登录态跨域同步（passport 的 SSO 回调）会写到的另外两个站点，列在这里只是
#: 为了在主域被清掉、旁域仍留有同名 Cookie 时多一次机会；它们**不是**必需的。
#: 本机无法实证：Chromium 系（edge/chrome）在 v130 appbound 加密下非管理员无法解密，
#: firefox 配置里没有 B 站 Cookie，因此没有拿到真实域名样本；上面的判断来自
#: passport 的写入域约定，而不是本机抓取结果。多写域名的唯一代价是多取到几条无关
#: Cookie，``normalize_cookies`` 会按名字去重后交给 ``save`` 的必需键校验兜底。
BILI_DOMAINS: tuple[str, ...] = ("bilibili.com", "biligame.com", "bigfun.cn")

#: Default on-disk location, relative to the project root.  Documentation only --
#: the store resolves ``local_data_paths.BILI_UPLOAD_STATE_DIR`` at construction
#: time so the test harness's redirect applies and product code never derives a
#: data path from ``__file__`` (AGENTS.md).  Every path also stays injectable
#: through ``BiliCredentialStore(directory=...)`` -- same trick as
#: ``CookieSentinel(app_root=...)`` (cookie_sentinel.py:34-38).
#:
#: It used to be ``state/bili_upload`` in the project root: a third on-disk root
#: holding plaintext cookies, which no amount of "delete local_data/ to reset"
#: could clear (N-13).
DEFAULT_CREDENTIAL_SUBDIR = ("local_data", "bili_upload")
CREDENTIAL_FILENAME = "credential.json"
#: Legacy sidecar. Written until the layout below replaced it; still *read* when
#: the combined file predates the change, and still removed by ``clear()``.
METADATA_FILENAME = "credential.meta.json"

#: Layout marker for the combined file. ``1`` was never written -- it is the
#: implicit shape of the old flat ``credential.json`` plus its sidecar, which
#: :meth:`BiliCredentialStore.load` still reads.
#:
#: 为什么合并成一个文件：两次 ``os.replace`` 之间崩溃会留下「新 cookie + 旧
#: metadata」。换号时界面显示旧账号名（以为投给 A、实际投给 B），续期时
#: ``expires_at`` 仍是旧的过期时间，于是一份完全可用的凭据被 ``is_expired()``
#: 判成过期。一次 replace 之后，cookie 与它的元数据不可能再各自为政。
CREDENTIAL_VERSION = 2
_COOKIES_KEY = "cookies"
_METADATA_KEY = "metadata"

#: rookiepy browser entry points, mirrored from ``AuthSource`` (auth_service.py:18-46).
SUPPORTED_BROWSERS: tuple[str, ...] = (
    "edge",
    "chrome",
    "chromium",
    "brave",
    "opera",
    "opera_gx",
    "vivaldi",
    "arc",
    "firefox",
    "librewolf",
)

#: Chromium-family browsers whose v130+ appbound encryption turns a plain failure
#: into an elevation problem (auth_service.py:47, :143).
_CHROMIUM_BROWSERS = frozenset(SUPPORTED_BROWSERS) - {"firefox", "librewolf"}
_ELEVATION_TOKENS = ("admin", "appbound", "v130", "decrypt")

_NETSCAPE_FIELD_COUNT = 7


@dataclass(frozen=True, slots=True)
class CookieRecord:
    """One cookie with the attributes the three input shapes can carry.

    ``__repr__`` is suppressed below: a dataclass repr would print ``value``.
    """

    name: str
    value: str
    domain: str = ""
    expires: float | None = None

    def __repr__(self) -> str:  # pragma: no cover - trivial, but load-bearing
        return f"CookieRecord(name={self.name!r}, domain={self.domain!r}, value=<redacted>)"

    __str__ = __repr__


# --------------------------------------------------------------- shape adapters


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _expiry(value: Any) -> float | None:
    """Return a positive unix timestamp, or ``None`` for session/unknown cookies."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _records_from_mapping(raw: Mapping[str, Any]) -> list[CookieRecord]:
    """Shape 1: biliup's own nested structure, or an already flat mapping.

    Nested is recognised by the ``cookie_info`` key (upstream bili_webup.py:352);
    anything else is read as a flat ``name -> value`` mapping.
    """
    info = raw.get("cookie_info")
    if isinstance(info, Mapping):
        entries = info.get("cookies")
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
            raise CookieInvalidError(
                "cookie_info.cookies 不是列表，收到 " + type(entries).__name__ + "。"
            )
        return _records_from_sequence(entries)
    records = [
        CookieRecord(name=_text(name), value=value.strip())
        for name, value in raw.items()
        if _text(name) and isinstance(value, str) and value.strip()
    ]
    if not records:
        raise CookieInvalidError("扁平 Cookie 映射里没有任何可用的字符串键值对。")
    return records


def _records_from_sequence(raw: Sequence[Any]) -> list[CookieRecord]:
    """Shapes 1b/3: a list of cookie mappings.

    This covers both biliup's ``cookie_info.cookies`` entries (``name``/``value``
    only) and rookiepy's output. rookiepy emits mappings with the keys
    ``domain``/``path``/``secure``/``expires``/``name``/``value``/``http_only`` --
    verified against the installed package's own consumer
    ``rookiepy.to_cookiejar`` (``rookiepy/__init__.py``), which indexes exactly
    those seven keys. ``AuthService._extract_browser`` (auth_service.py:146)
    normalises each entry with ``dict(cookie)``, so the objects behave as mappings.
    """
    records: list[CookieRecord] = []
    for entry in raw:
        item = dict(entry) if isinstance(entry, Mapping) else None
        if item is None:
            raise CookieInvalidError(
                "Cookie 列表里出现了非映射元素，收到 " + type(entry).__name__ + "。"
            )
        name = _text(item.get("name"))
        value = item.get("value")
        if not name or not isinstance(value, str) or not value.strip():
            continue
        records.append(
            CookieRecord(
                name=name,
                value=value.strip(),
                domain=_text(item.get("domain")).lstrip(".").lower(),
                expires=_expiry(item.get("expires") if "expires" in item else item.get("expiry")),
            )
        )
    if not records:
        raise CookieInvalidError("Cookie 列表里没有任何带取值的条目。")
    return records


def _records_from_netscape_text(text: str) -> list[CookieRecord]:
    """Shape 2: Netscape cookie text, parsed leniently.

    Format matches what ``CookieSentinel`` writes and reads (cookie_sentinel.py:138-164,
    :268-310): a ``# ... cookie file`` header line, then tab-separated
    ``domain / include_subdomains / path / secure / expires / name / value`` rows,
    with an optional ``#HttpOnly_`` prefix on the domain. Parsing is lenient for the
    same reason as upstream: one stray hand-written line must not void an otherwise
    usable file. The header is *not* required here -- files exported by browser
    extensions occasionally omit it, and unlike the download side we have the
    required-key check as the real gate.
    """
    records: list[CookieRecord] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#HttpOnly_"):
            line = line.replace("#HttpOnly_", "", 1)
        elif stripped.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != _NETSCAPE_FIELD_COUNT:
            continue
        domain, _include_subdomains, _path, secure, expires, name, value = fields
        if not domain or secure not in {"TRUE", "FALSE"} or not name or not value:
            continue
        records.append(
            CookieRecord(
                name=name.strip(),
                value=value.strip(),
                domain=domain.lstrip(".").lower(),
                expires=_expiry(expires),
            )
        )
    if not records:
        raise CookieInvalidError("Netscape Cookie 文本里没有解析出任何 Cookie 行。")
    return records


def _records_from_string(raw: str) -> list[CookieRecord]:
    """Decide whether a string is Netscape *content* or a *path* to it.

    判据，按顺序（写进 docstring 是硬要求）：

    1. 含换行（``\\n`` 或 ``\\r``）→ 当作文本内容。合法路径不含换行。
    2. 否则 ``os.path.isfile`` 为真 → 当作路径，按 ``utf-8-sig`` 读取
       （与 cookie_sentinel.py:46 一致：BOM 是记事本导出的常态）。
    3. 否则含制表符 → 当作单行文本内容（只有一条 Cookie 且没有尾随换行时会走这里）。
    4. 都不满足 → ``CookieInvalidError``：既不是能读到的文件，也不像 Netscape 文本。
    """
    candidate = raw.strip()
    if not candidate:
        raise CookieInvalidError("收到空字符串，无法判断是 Cookie 文本还是文件路径。")
    if "\n" in raw or "\r" in raw:
        return _records_from_netscape_text(raw)
    try:
        is_file = os.path.isfile(candidate)
    except (OSError, ValueError):
        is_file = False
    if is_file:
        try:
            return _records_from_netscape_text(Path(candidate).read_text(encoding="utf-8-sig"))
        except OSError as error:
            raise CookieInvalidError(f"无法读取 Cookie 文件：{type(error).__name__}。") from error
    if "\t" in raw:
        return _records_from_netscape_text(raw)
    raise CookieInvalidError("字符串既不是存在的文件路径，也不像 Netscape Cookie 文本。")


def parse_cookie_records(raw: Any) -> list[CookieRecord]:
    """Parse any of the three accepted shapes into attribute-carrying records.

    Unlike :func:`normalize_cookies` this keeps ``domain``/``expires``, which the
    sidecar needs. Raises :class:`CookieInvalidError` for anything unrecognised;
    the message names the *type* received and never a cookie value.
    """
    if isinstance(raw, CookieRecord):
        return [raw]
    if isinstance(raw, Mapping):
        return _records_from_mapping(raw)
    if isinstance(raw, (str, bytes)):
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8-sig")
            except UnicodeDecodeError as error:
                raise CookieInvalidError("Cookie 字节串不是合法的 UTF-8 文本。") from error
        return _records_from_string(raw)
    if isinstance(raw, Path):
        return _records_from_string(str(raw))
    if isinstance(raw, Sequence):
        return _records_from_sequence(raw)
    if isinstance(raw, Iterable):
        return _records_from_sequence(list(raw))
    raise CookieInvalidError(f"无法识别的 Cookie 形态，收到 {type(raw).__name__}。")


def normalize_cookies(raw: Any) -> dict[str, str]:
    """Flatten any accepted cookie shape into a ``name -> value`` mapping.

    Accepted shapes:

    1. biliup's nested ``{"cookie_info": {"cookies": [{"name", "value"}, ...]}}``
       (bili_webup.py:352), or an already flat ``{"SESSDATA": "...", ...}`` mapping.
    2. Netscape cookie text -- either the content itself or a path to a file
       holding it; see :func:`_records_from_string` for the exact discriminator.
    3. rookiepy output: a list of mappings carrying
       ``name``/``value``/``domain``/``expires``/...

    Later entries win on a duplicated name, and only cookies whose domain is
    bilibili-related (or which carry no domain at all, as in shape 1) are kept
    when *any* domain information is present -- a Netscape file exported for the
    whole browser must not let a same-named cookie from another site through.
    """
    records = parse_cookie_records(raw)
    relevant = [record for record in records if not record.domain or _is_bili_domain(record.domain)]
    if records and not relevant:
        # No `relevant or records` fallback: every record carried a domain and
        # none was bilibili's, i.e. this is somebody else's cookie jar (a
        # YouTube cookies.txt, say).  Falling back to the unfiltered set would
        # hand a same-named cross-site cookie straight through the domain filter
        # this function exists to enforce.  Records with no domain at all (a
        # flat name->value mapping) still pass above, so this only rejects the
        # genuinely foreign case.
        raise CookieInvalidError("这些 Cookie 不属于 bilibili，请重新导出。")
    flat = {record.name: record.value for record in relevant}
    if not flat:
        raise CookieInvalidError("归一化后没有得到任何 Cookie。")
    return flat


def extract_sessdata_expiry(raw: Any) -> float | None:
    """Return ``SESSDATA``'s expiry as a unix timestamp, if the shape carries one.

    Shape 1's flat/nested forms have no attributes at all, so ``None`` is the
    normal answer there; shapes 2 and 3 do carry it.
    """
    for record in parse_cookie_records(raw):
        if record.name == "SESSDATA" and record.expires:
            return record.expires
    return None


def _is_bili_domain(domain: str) -> bool:
    normalized = domain.lstrip(".").lower()
    return any(normalized == suffix or normalized.endswith(f".{suffix}") for suffix in BILI_DOMAINS)


def _missing_required(cookies: Mapping[str, Any]) -> tuple[str, ...]:
    present = {
        str(name)
        for name, value in cookies.items()
        if isinstance(value, str) and value.strip()
    }
    return tuple(sorted(REQUIRED_COOKIE_KEYS - present))


def _safe(message: str, cookies: Mapping[str, Any] | None = None) -> str:
    """Redact a diagnostic string, feeding the known cookie values in as secrets."""
    secrets = [value for value in (cookies or {}).values() if isinstance(value, str)]
    return redact_text(message, extra_secrets=secrets)


# ------------------------------------------------------------------- the store


class BiliCredentialStore:
    """Own one bilibili credential file plus a non-sensitive metadata sidecar."""

    def __init__(self, directory: str | Path | None = None) -> None:
        if directory is None:
            # Resolved through the module, not imported by value: the test
            # harness redirects local_data_paths at import time so nothing here
            # writes into the developer's own local_data/ (same reasoning as
            # ``BiliDraftStore``).
            from subforge_app import local_data_paths

            self.directory = Path(local_data_paths.BILI_UPLOAD_STATE_DIR)
        else:
            self.directory = Path(directory)
        self.credential_path = self.directory / CREDENTIAL_FILENAME
        self.metadata_path = self.directory / METADATA_FILENAME

    def __repr__(self) -> str:
        return f"BiliCredentialStore(directory={str(self.directory)!r})"

    # -- write ---------------------------------------------------------------

    def save(
        self,
        cookies: Mapping[str, str],
        *,
        source: str,
        expires_at: float | None = None,
    ) -> None:
        """Validate, then atomically install the credential and its sidecar.

        ``expires_at`` is optional because shape 1 carries no cookie attributes;
        callers holding a richer shape should pass
        ``extract_sessdata_expiry(raw)``.
        """
        missing = _missing_required(cookies)
        if missing:
            # 只报缺失的**键名**，不带任何取值。
            raise CookieInvalidError("缺少必需的 Cookie 键：" + "、".join(missing) + "。")

        flat = {
            str(name): value.strip()
            for name, value in cookies.items()
            if isinstance(name, str) and isinstance(value, str) and value.strip()
        }
        metadata = {
            # DedeUserID 是账号 ID，不是密钥，可以留在 sidecar 里用于展示当前账号。
            "dede_user_id": flat.get("DedeUserID", ""),
            "source": str(source or "unknown"),
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "cookie_names": sorted(flat),  # 只有键名，没有取值
            "cookie_count": len(flat),
            "expires_at": float(expires_at) if expires_at else None,
        }

        self.directory.mkdir(parents=True, exist_ok=True)
        # 固定名的 `.json.tmp` 会被两个进程/线程互相踩（bili_drafts.py 早就用
        # pid + uuid 解决了，这里跟上）。
        credential_tmp = self.credential_path.with_suffix(
            f".json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        payload = {
            "version": CREDENTIAL_VERSION,
            _COOKIES_KEY: flat,
            _METADATA_KEY: metadata,
        }
        credential_tmp.write_text(
            json.dumps(payload, ensure_ascii=True, sort_keys=True),
            encoding="utf-8",
            newline="\n",
        )
        try:
            # Best effort only: on Windows this merely toggles the read-only bit and
            # cannot express POSIX 0600. See the module docstring -- the real
            # boundary is `state/` being excluded wholesale by the root .gitignore.
            os.chmod(credential_tmp, 0o600)
        except OSError:
            pass
        try:
            # Windows 上 os.replace 到带只读位的目标会抛 PermissionError；
            # user_settings.py:597 早就处理了，这里共用同一段逻辑。
            with writable_replace_target(self.credential_path):
                os.replace(credential_tmp, self.credential_path)
        except Exception:
            credential_tmp.unlink(missing_ok=True)
            raise
        # 升级完成：旧 sidecar 此后不再被读到（load_metadata 优先读合并文件），
        # 留着只会是一份永远对不上的陈旧元数据。
        try:
            self.metadata_path.unlink(missing_ok=True)
        except OSError:
            logger.debug("[credential] 旧 sidecar 未能删除，将被忽略。", exc_info=True)
        logger.info(
            "[credential] 已保存 B 站凭据：source=%s, 键=%s",
            metadata["source"],
            ",".join(metadata["cookie_names"]),
        )

    # -- read ----------------------------------------------------------------

    def _read_credential_file(self) -> Mapping[str, Any]:
        """Parse ``credential.json``, raising the same errors ``load`` promises."""
        try:
            text = self.credential_path.read_text(encoding="utf-8-sig")
        except FileNotFoundError as error:
            raise CredentialNotFoundError(f"凭据文件不存在：{self.credential_path.name}。") from error
        except OSError as error:
            raise CredentialNotFoundError(
                f"无法访问凭据文件：{type(error).__name__}。"
            ) from error
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            # 绝不把 `text` 或异常的 `doc` 片段带进消息：那是明文 Cookie。
            raise CookieInvalidError(
                f"凭据文件不是合法 JSON（第 {error.lineno} 行）。"
            ) from error
        if not isinstance(data, Mapping):
            raise CookieInvalidError(f"凭据文件的顶层不是对象，收到 {type(data).__name__}。")
        return data

    @staticmethod
    def _cookie_section(data: Mapping[str, Any]) -> Mapping[str, Any]:
        """The cookie half of either layout.

        New layout: ``{"version": 2, "cookies": {...}, "metadata": {...}}``.
        Old layout: the top level *is* the flat cookie mapping.  Discriminating
        on the presence of a mapping-valued ``cookies`` key is safe because a
        cookie value is always a string, never a mapping.
        """
        nested = data.get(_COOKIES_KEY)
        return nested if isinstance(nested, Mapping) else data

    def load(self) -> dict[str, str]:
        """Return the stored flat cookie mapping.

        Reads the combined file, and falls back to the pre-merge layout (a flat
        ``credential.json`` plus a ``credential.meta.json`` sidecar) so an
        existing install keeps working; the next :meth:`save` upgrades it.

        Raises :class:`CredentialNotFoundError` when nothing is stored and
        :class:`CookieInvalidError` when the file cannot be parsed or has lost a
        required key.
        """
        section = self._cookie_section(self._read_credential_file())
        flat = {
            str(name): value
            for name, value in section.items()
            if isinstance(name, str) and isinstance(value, str) and value.strip()
        }
        missing = _missing_required(flat)
        if missing:
            raise CookieInvalidError("凭据文件缺少必需的 Cookie 键：" + "、".join(missing) + "。")
        return flat

    def load_metadata(self) -> dict[str, Any]:
        """Return the metadata block, or ``{}`` when it is missing or unreadable.

        Prefers the combined file, because that one is guaranteed to describe the
        cookies sitting next to it.  A legacy sidecar is only consulted when the
        combined file carries no metadata at all -- that is the pre-merge install,
        where the two really can disagree.
        """
        try:
            data = self._read_credential_file()
        except (CredentialNotFoundError, CookieInvalidError):
            data = {}
        block = data.get(_METADATA_KEY)
        if isinstance(block, Mapping):
            return dict(block)
        try:
            legacy = json.loads(self.metadata_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return {}
        return dict(legacy) if isinstance(legacy, Mapping) else {}

    def account_identity(self) -> str:
        """A non-sensitive "which account, which import" fingerprint.

        Two things have to be distinguishable for a *queued* submission to be
        safe (N-01): the account itself (``DedeUserID``, an account id, not a
        secret) and the credential *generation* (``saved_at``, bumped by every
        import).  A queued task records this string when the user confirms and
        the upload refuses to start when it no longer matches, so importing
        another account -- or re-importing after the confirmation -- can no
        longer redirect a confirmed archive to a different channel.

        Deliberately **not** a cookie snapshot: nothing here is secret, so the
        value may sit in memory on a GUI task, be logged, and be compared freely.
        Returns ``""`` when nothing is stored, which the comparison treats as a
        mismatch rather than as "anything goes".
        """
        metadata = self.load_metadata()
        uid = str(metadata.get("dede_user_id") or "")
        generation = str(metadata.get("saved_at") or "")
        if not uid:
            # Pre-merge layout, or a metadata block that lost the field: the
            # cookie mapping still carries the account id.  Only that one key is
            # read out of it, and only an id -- never a cookie value -- travels on.
            try:
                uid = str(self.load().get("DedeUserID", "") or "")
            except BiliUploadError:
                return ""
        if not generation:
            try:
                generation = str(self.credential_path.stat().st_mtime_ns)
            except OSError:
                generation = ""
        if not uid and not generation:
            return ""
        return f"uid={uid}|gen={generation}"

    def exists(self) -> bool:
        return self.credential_path.is_file()

    def is_expired(self) -> bool:
        """Judge expiry from the sidecar only -- never by reading cookie values.

        Conservative on purpose: no expiry information means "not known to be
        expired", because a session cookie without an expiry timestamp is perfectly
        normal and refusing to upload over it would be worse than trying.
        """
        expires_at = self.load_metadata().get("expires_at")
        try:
            deadline = float(expires_at) if expires_at is not None else 0.0
        except (TypeError, ValueError):
            deadline = 0.0
        if deadline <= 0:
            logger.debug("[credential] sidecar 没有过期时间，按未过期处理。")
            return False
        return deadline <= time.time()

    def ensure_usable(self) -> dict[str, str]:
        """Load and reject an expired credential in one call.

        Convenience for the upload path so callers do not have to remember the
        ``load()`` + ``is_expired()`` ordering.
        """
        cookies = self.load()
        if self.is_expired():
            raise CookieExpiredError("sidecar 记录的登录态过期时间已过。")
        return cookies

    # -- delete --------------------------------------------------------------

    def clear(self) -> None:
        """Remove both files. Idempotent: a missing file is not an error."""
        for path in (self.credential_path, self.metadata_path):
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                logger.warning(
                    "[credential] 删除 %s 失败：%s", path.name, _safe(f"{type(error).__name__}")
                )

    # -- import --------------------------------------------------------------

    def save_from(self, raw: Any, *, source: str) -> dict[str, str]:
        """Normalize any accepted shape, persist it, and return the flat mapping."""
        cookies = normalize_cookies(raw)
        self.save(cookies, source=source, expires_at=extract_sessdata_expiry(raw))
        return cookies


# ------------------------------------------------------------ browser extraction


def extract_from_browser(browser: str) -> dict[str, str]:
    """Read bilibili cookies out of an installed browser through rookiepy.

    与 ``media_source/auth/auth_service.py:131`` 的 ``AuthService._extract_browser``
    重复，后续可抽公共 helper。这里没有直接复用：那是 ``AuthService`` 的
    ``@staticmethod``，签名吃的是 ``media_source`` 的 ``AuthSource`` 枚举，域名列表
    ``["youtube.com", "google.com", "googleapis.com"]`` 也写死在函数体里
    (auth_service.py:140)。让它接受 bilibili 域名必须改 ``media_source/``，而本批次
    禁止改动 ``media_source/``；从 ``media_sink`` 反向 import ``media_source`` 的私有
    方法又会把下载侧的认证枚举拖进上传侧的依赖图。因此在本文件内重新实现，并保留
    上游那条「Chromium v130 appbound 加密 → 需要提权」的错误识别。
    """
    name = _text(browser).lower()
    if name not in SUPPORTED_BROWSERS:
        raise CookieInvalidError(f"不支持的浏览器：{name or '(空)'}。")
    try:
        import rookiepy
    except ImportError as error:
        raise CookieInvalidError("未安装 rookiepy，无法从浏览器导入 Cookie。") from error
    extractor = getattr(rookiepy, name, None)
    if extractor is None:
        raise CookieInvalidError(f"rookiepy 不支持 {name}。")
    try:
        cookies = extractor(list(BILI_DOMAINS))
    except Exception as error:
        message = _safe(str(error))
        if name in _CHROMIUM_BROWSERS and any(
            token in message.lower() for token in _ELEVATION_TOKENS
        ):
            raise CookieInvalidError(
                f"{name} 的 Cookie 库需要管理员权限才能解密，请以管理员身份重试。"
            ) from error
        raise CookieInvalidError(f"读取 {name} 的 Cookie 失败：{type(error).__name__}。") from error
    # `dict(cookie)` mirrors auth_service.py:146 -- rookiepy entries are mapping-like
    # but not always real dicts.
    entries = [dict(cookie) if isinstance(cookie, Mapping) else vars(cookie) for cookie in cookies]
    if not entries:
        raise CookieInvalidError(f"{name} 里没有找到任何 B 站 Cookie，请先在浏览器中登录。")
    return normalize_cookies(entries)


__all__ = [
    "BILI_DOMAINS",
    "CREDENTIAL_FILENAME",
    "CREDENTIAL_VERSION",
    "DEFAULT_CREDENTIAL_SUBDIR",
    "METADATA_FILENAME",
    "REQUIRED_COOKIE_KEYS",
    "SUPPORTED_BROWSERS",
    "BiliCredentialStore",
    "CookieRecord",
    "extract_from_browser",
    "extract_sessdata_expiry",
    "normalize_cookies",
    "parse_cookie_records",
]
