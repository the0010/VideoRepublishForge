"""TV-flavoured qrcode login for the bilibili upload core, UI-agnostic.

Ported from biliup ``biliup/plugins/bili_webup.py`` (MIT, Copyright (c) 2019
ForgQi) -- ``BiliBili.get_qrcode`` (:207) and ``BiliBili.login_by_qrcode`` (:221).
Upstream: https://github.com/biliup/biliup
License text: ``THIRD_PARTY_LICENSES/biliup-MIT.txt``

Local changes
-------------
1. ``login_by_qrcode`` is ``async`` upstream (:221) and owns its own polling loop
   (``for i in range(0, 120): await asyncio.sleep(1)``, :230-231).  Here the two
   concerns are split: :func:`poll_qrcode` is a **synchronous single poll**, and
   :func:`wait_for_scan` is an optional blocking driver built on top of it.  The
   GUI is fixed to PyQt5 without ``qasync`` (``AGENTS.md``), so a coroutine would
   have forced an event loop into the UI thread; a single sync primitive can be
   driven by a ``QTimer`` on the UI thread or by :func:`wait_for_scan` inside a
   ``QThread``.
2. No image is produced.  Upstream never rendered one either, but the obvious
   next step would be a ``qrcode``/``Pillow`` dependency; this project adds no new
   third-party dependency, so :class:`QrcodeSession` exposes the payload URL and
   the rendering choice belongs to the GUI layer.
3. Cancellation and timeout.  Upstream's loop can only be escaped by success or
   by its fixed 120-iteration budget, and it then raises a bare ``str`` (:235,
   an upstream defect -- ``raise "Qrcode timeout"`` is a ``TypeError`` at
   runtime).  :func:`wait_for_scan` takes a ``threading.Event`` and a wall-clock
   timeout, matching the cooperative-cancel convention of
   ``gui/bili_upload_queue.py`` / ``media_sink/bili/client.py``.
4. Distinguishable states.  Upstream only ever compares ``code`` with ``0``
   (:233), collapsing "not scanned", "scanned but unconfirmed" and "expired"
   into a single "keep looping".  :class:`QrcodeState` separates them so the GUI
   can tell the user what to do next.  See :data:`_POLL_CODE_STATES` for exactly
   which of those numeric codes are upstream-verified and which are not.
5. Local expiry.  The qrcode is treated as expired once
   :data:`QRCODE_TTL_SECONDS` have passed since it was issued, without waiting
   for the server to say so -- upstream has no notion of the qrcode's age.
6. Redaction.  Upstream returns the raw response and prints nothing; here every
   diagnostic path goes through ``core.redaction.redact_text``, and the qrcode
   URL is treated as a credential in its own right (see below).
7. Transport.  Upstream owns a bare ``requests.Session`` and lets
   ``requests``/JSON exceptions escape.  This module borrows an existing
   :class:`~media_sink.bili.client.BiliBiliClient` through its public extension
   surface (``request_json`` / ``register_secret`` only) so transport failures
   already arrive classified as ``BiliUploadError`` subclasses.
8. ``http://`` -> ``https://`` on both endpoints (upstream :215, :231), matching
   what ``client.py`` already did for the endpoints it kept.

安全性说明：**二维码 URL 在有效期内等同于登录凭据**——任何拿到它的人都能扫码把
自己的账号（或把用户的账号）接进这次登录。因此 URL 和 ``auth_code`` 与 Cookie
同级对待：它们只出现在返回值里，绝不完整进入日志或异常消息。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from core.redaction import redact_text

from ..errors import (
    CONTEXT_LOGIN,
    BiliUploadError,
    CookieInvalidError,
    LoginFailedError,
    classify_bili_response,
)
from .credential import REQUIRED_COOKIE_KEYS, normalize_cookies

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Endpoints and the TV app credentials, verbatim from upstream.
# --------------------------------------------------------------------------- #
#: upstream :215 (``http://`` there, see local change 8).
QRCODE_AUTH_CODE_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/auth_code"
#: upstream :231.
QRCODE_POLL_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/poll"

#: upstream :209 / :223.  The public TV client id; not a secret.
APP_KEY = "4409e2ce8ffd12b8"
#: upstream :214 / :229 -- the salt appended before the md5 signature.  Also not a
#: secret (it ships in every bilibili TV client), but it is fed to ``redact_text``
#: as an extra secret anyway so it can never end up quoted in a log line.
APP_SEC = "59b43e04ad6965f34319062b478f83dd"

#: How long an issued qrcode is assumed to stay valid.  Upstream has no such
#: constant; it polls once a second for 120 iterations (:230) and lets the server
#: decide.  180s is bilibili's documented qrcode lifetime and is used here only to
#: fail *early* -- a server-side ``86038`` still wins whenever it arrives first.
QRCODE_TTL_SECONDS = 180.0

#: Default gap between two polls in :func:`wait_for_scan`.  Upstream uses 1s
#: (:231); 2s halves the request rate for a flow whose median duration is
#: dominated by how fast a human picks up a phone.
DEFAULT_POLL_INTERVAL_SECONDS = 2.0

#: Default wall-clock budget for :func:`wait_for_scan`, aligned with the qrcode's
#: own lifetime rather than with upstream's 120s (:230).
DEFAULT_WAIT_TIMEOUT_SECONDS = QRCODE_TTL_SECONDS

#: Per-request network timeout, upstream :216 / :232.
_REQUEST_TIMEOUT_SECONDS = 5


class QrcodeState(str, Enum):
    """Terminal and non-terminal states of one qrcode login attempt.

    ``str``-backed like every other enum in ``media_sink`` (``errors.py``:9, :16),
    so a state can be dropped straight into a Qt signal or a log line.
    """

    #: Nobody has scanned the code yet.
    WAITING = "waiting"
    #: Scanned on the phone; the user still has to press "confirm".
    SCANNED = "scanned"
    #: Terminal. ``QrcodePollResult.cookies`` is populated.
    SUCCESS = "success"
    #: Terminal. Either the server said so, or the local TTL ran out.
    EXPIRED = "expired"
    #: Terminal. Produced locally by :func:`wait_for_scan` when its
    #: ``cancel_event`` fires -- the server has no "user gave up" code.
    CANCELLED = "cancelled"


#: States after which polling must stop.
_TERMINAL_STATES = frozenset({QrcodeState.SUCCESS, QrcodeState.EXPIRED, QrcodeState.CANCELLED})

#: Numeric ``code`` -> state.
#:
#: 核实情况（如实记录，不夸大）：
#:
#: * ``0`` 是**唯一**能从上游源码核实的取值——``get_qrcode`` :218 和
#:   ``login_by_qrcode`` :233 都只写了 ``r["code"] == 0``，别的分支根本不存在。
#: * ``86038`` / ``86090`` / ``86039`` / ``86101`` **不在上游源码里**，也**没有**
#:   在本机联网核对过（本模块的测试一条真实网络用例都没有）。它们来自 B 站
#:   passport 接口公开文档中长期稳定的取值约定，写在这里是为了让 GUI 能区分
#:   「没扫」「扫了没确认」「过期」，而不是为了断言它们一定正确。
#: * 兜底策略因此是保守的：**未知的非零 code 一律按 WAITING 处理**（见
#:   :func:`_state_for_code`），也就是「继续等」，而不是猜成过期把用户踢出去。
#:   真正的终止兜底是本地 TTL 与 :func:`wait_for_scan` 的超时。
_POLL_CODE_STATES: dict[int, QrcodeState] = {
    0: QrcodeState.SUCCESS,       # upstream-verified, bili_webup.py:233
    86038: QrcodeState.EXPIRED,   # not in upstream, not verified locally
    86090: QrcodeState.SCANNED,   # not in upstream, not verified locally
    86039: QrcodeState.WAITING,   # not in upstream; TV flow's "尚未确认"
    86101: QrcodeState.WAITING,   # not in upstream; web flow's "未扫码"
}


def _state_for_code(code: int) -> QrcodeState:
    """Map a poll ``code`` onto a state, defaulting to "keep waiting".

    Deliberately not ``EXPIRED``: guessing "expired" for a code we have never
    seen would abort a login that was merely in an unfamiliar intermediate state.
    """
    return _POLL_CODE_STATES.get(code, QrcodeState.WAITING)


# --------------------------------------------------------------------------- #
# Value objects
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class QrcodeSession:
    """One issued qrcode.

    ``url`` is the payload the GUI has to render into an image; ``auth_code`` is
    the handle every poll carries (upstream :224).  Both are login-equivalent for
    as long as the code lives, so ``__repr__`` is overridden -- a dataclass repr
    would print them into any log line that formats the object.
    """

    #: The string to encode into the qrcode image. **Login-equivalent.**
    url: str
    #: upstream ``value["data"]["auth_code"]`` (:224). **Login-equivalent.**
    auth_code: str
    #: ``time.monotonic()`` when the code was issued -- monotonic on purpose, so a
    #: system clock change cannot make a live code look expired or vice versa.
    created_at: float = field(default_factory=time.monotonic)
    #: Overridable so tests can force expiry without sleeping.
    ttl_seconds: float = QRCODE_TTL_SECONDS

    def __repr__(self) -> str:
        return (
            "QrcodeSession(url=<redacted>, auth_code=<redacted>, "
            f"age={self.age_seconds:.1f}s, expired={self.is_expired})"
        )

    __str__ = __repr__

    @property
    def age_seconds(self) -> float:
        return max(time.monotonic() - self.created_at, 0.0)

    @property
    def seconds_remaining(self) -> float:
        return max(self.ttl_seconds - self.age_seconds, 0.0)

    @property
    def is_expired(self) -> bool:
        return self.age_seconds >= self.ttl_seconds

    @property
    def secrets(self) -> tuple[str, ...]:
        """Values of this session that must never be logged verbatim."""
        return tuple(value for value in (self.url, self.auth_code) if value)


@dataclass(frozen=True, slots=True)
class QrcodePollResult:
    """The outcome of exactly one poll.

    ``cookies`` is non-empty only for :attr:`QrcodeState.SUCCESS`, and its shape is
    the flat ``name -> value`` mapping produced by
    ``media_sink.bili.credential.normalize_cookies`` -- i.e. it can be handed to
    ``BiliCredentialStore.save(...)`` unchanged.
    """

    state: QrcodeState
    #: The raw API ``code``; ``-1`` for locally-produced results (TTL, cancel).
    code: int = -1
    #: Diagnostic only -- may be raw server text, never shown as the headline.
    message: str = ""
    #: Flat cookie mapping, ``normalize_cookies``-shaped. **Secret.**
    cookies: Mapping[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        return (
            f"QrcodePollResult(state={self.state.value!r}, code={self.code}, "
            f"cookie_names={sorted(self.cookies)!r})"
        )

    __str__ = __repr__

    @property
    def is_final(self) -> bool:
        """Whether polling must stop."""
        return self.state in _TERMINAL_STATES


# --------------------------------------------------------------------------- #
# Signing
# --------------------------------------------------------------------------- #
def _sign(params: dict[str, Any]) -> dict[str, Any]:
    """Append the ``sign`` field, upstream :213-214 / :228-229.

    The signature is ``md5(urlencode(params) + APP_SEC)``; insertion order is the
    signed order, so this function must not sort ``params``.
    """
    signed = dict(params)
    payload = f"{urllib.parse.urlencode(signed)}{APP_SEC}".encode()
    signed["sign"] = hashlib.md5(payload).hexdigest()
    return signed


def _safe(text: str, *secrets: str | None) -> str:
    """Redact a diagnostic string, feeding in the concrete values we hold."""
    return redact_text(text, extra_secrets=(APP_SEC, *secrets))


def _response_data(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise LoginFailedError(f"qrcode response carried no data object: {type(data).__name__}")
    return data


# --------------------------------------------------------------------------- #
# Step 1: ask for a qrcode
# --------------------------------------------------------------------------- #
def request_qrcode(client: Any, *, ttl_seconds: float = QRCODE_TTL_SECONDS) -> QrcodeSession:
    """Ask passport for a fresh qrcode (upstream ``get_qrcode`` :207).

    ``client`` is a :class:`~media_sink.bili.client.BiliBiliClient` -- or anything
    exposing its ``request_json`` / ``register_secret`` extension surface, which
    is what the tests inject.  It does **not** have to be logged in; this call is
    the thing that produces a login.

    Upstream returns the raw response dict, or implicitly ``None`` when the code
    is non-zero (:218-219 has no ``else``), which turns the failure into an
    ``AttributeError`` two frames later.  Here a non-zero code is classified into
    a ``BiliUploadError`` immediately.

    :raises BiliUploadError: on transport failure, a non-zero API code, or a
        response missing ``url`` / ``auth_code``.
    """
    params = _sign(
        {
            "appkey": APP_KEY,
            "local_id": "0",
            "ts": int(time.time()),
        }
    )
    payload = client.request_json(
        "post", QRCODE_AUTH_CODE_URL, data=params, timeout=_REQUEST_TIMEOUT_SECONDS
    )
    code = _as_int(payload.get("code"))
    if code != 0:
        message = str(payload.get("message", ""))
        logger.warning("[qrcode] 申请二维码失败：code=%s", code)
        # ``CONTEXT_LOGIN``: the user is at the login screen, so a failure here is
        # a login failure, not a submission failure (see ``errors.py``).
        raise classify_bili_response(code, message, CONTEXT_LOGIN)

    data = _response_data(payload)
    url = str(data.get("url") or "").strip()
    auth_code = str(data.get("auth_code") or "").strip()
    if not url or not auth_code:
        # Never quote the partial payload: whichever half arrived is still secret.
        raise LoginFailedError("qrcode response was missing url or auth_code")

    session = QrcodeSession(url=url, auth_code=auth_code, ttl_seconds=float(ttl_seconds))
    _register_secrets(client, session.secrets)
    # 只记录「拿到了」和长度，绝不记录 URL 本身或它的任何前缀。
    logger.info("[qrcode] 已获取登录二维码，有效期约 %.0f 秒。", session.ttl_seconds)
    logger.debug("[qrcode] payload length=%s", len(url))
    return session


# --------------------------------------------------------------------------- #
# Step 2: poll once
# --------------------------------------------------------------------------- #
def poll_qrcode(client: Any, session: QrcodeSession) -> QrcodePollResult:
    """Poll the qrcode's status exactly once -- synchronous, never blocking long.

    This is the single primitive the GUI drives, either from a ``QTimer`` on the
    UI thread or from :func:`wait_for_scan` inside a ``QThread``.  Upstream's
    ``login_by_qrcode`` (:221) instead *is* the loop and is ``async``; see local
    change 1 in the module docstring.

    The local TTL is checked before the request, so an expired code costs no
    round trip.  On :attr:`QrcodeState.SUCCESS` the returned ``cookies`` mapping
    is already ``normalize_cookies``-shaped and required-key checked.

    :raises BiliUploadError: on transport failure, or when a ``code == 0``
        response does not actually carry the three required cookies.
    """
    if session.is_expired:
        logger.info("[qrcode] 二维码已超过本地有效期，停止轮询。")
        return QrcodePollResult(state=QrcodeState.EXPIRED, message="local ttl elapsed")

    params = _sign(
        {
            "appkey": APP_KEY,
            "auth_code": session.auth_code,
            "local_id": "0",
            "ts": int(time.time()),
        }
    )
    payload = client.request_json(
        "post", QRCODE_POLL_URL, data=params, timeout=_REQUEST_TIMEOUT_SECONDS
    )
    code = _as_int(payload.get("code"))
    message = str(payload.get("message", ""))
    state = _state_for_code(code)

    if state is not QrcodeState.SUCCESS:
        logger.debug("[qrcode] 轮询状态：%s (code=%s)", state.value, code)
        return QrcodePollResult(state=state, code=code, message=_safe(message, *session.secrets))

    cookies = _cookies_from_success(_response_data(payload), session)
    _register_secrets(client, tuple(cookies.values()))
    logger.info("[qrcode] 扫码登录成功，获得 Cookie 键：%s", ",".join(sorted(cookies)))
    return QrcodePollResult(state=QrcodeState.SUCCESS, code=code, cookies=cookies)


def _cookies_from_success(data: Mapping[str, Any], session: QrcodeSession) -> dict[str, str]:
    """Flatten the TV login payload into ``normalize_cookies``' output shape.

    The success payload nests the cookies exactly like the password-login
    response ``credential.normalize_cookies`` already handles -- upstream
    ``login_by_cookies`` reads ``cookie['cookie_info']['cookies']`` (:352) from
    the very same structure, and ``store`` (:273) persists it verbatim.  So the
    whole ``data`` object is handed to ``normalize_cookies``, which walks
    ``cookie_info.cookies`` and returns the flat mapping.
    """
    try:
        cookies = normalize_cookies(data)
    except BiliUploadError as error:
        # `error.detail` is already value-free by credential.py's own contract;
        # re-raise as a login-specific failure so the UI offers "log in again".
        raise CookieInvalidError(
            _safe(f"qrcode success payload was not usable: {error.detail}", *session.secrets)
        ) from error
    missing = sorted(REQUIRED_COOKIE_KEYS - {name for name, value in cookies.items() if value})
    if missing:
        # 只报缺失的键名，与 credential.save 的口径一致。
        raise CookieInvalidError("扫码返回的 Cookie 缺少必需键：" + "、".join(missing) + "。")
    return cookies


# --------------------------------------------------------------------------- #
# Step 3 (optional): block until a terminal state
# --------------------------------------------------------------------------- #
def wait_for_scan(
    client: Any,
    session: QrcodeSession,
    *,
    timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
    interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    cancel_event: threading.Event | None = None,
    on_state: Callable[[QrcodeState], None] | None = None,
) -> QrcodePollResult:
    """Poll until a terminal state, a timeout, or a cancel.  **Blocking.**

    **必须在工作线程里调用**（``QThread``/``QThreadPool``），绝不能在 GUI 主线程
    调用：它会一直阻塞到扫码完成或超时，主线程调用会让整个窗口失去响应。想在主
    线程驱动，请用 ``QTimer`` 反复调用 :func:`poll_qrcode`。

    Cancellation follows the same cooperative convention as
    ``client._raise_if_cancelled`` (client.py:898) and
    ``gui/bili_upload_queue.py``'s ``UploadWorker.cancel`` (:46): the caller owns a
    ``threading.Event``, sets it, and this function stops at its next check point.
    It differs in *how* it reports: a cancel is **returned** as
    :attr:`QrcodeState.CANCELLED` rather than raised as ``CancelledError``,
    because here the state is the return channel -- raising would make one of the
    five documented states unreachable and force the caller into a
    try/except just to learn the flow ended normally.  Terminal *failures*
    (transport, unusable cookies) still raise ``BiliUploadError`` subclasses.

    ``cancel_event`` is also what makes the wait interruptible: the gap between
    polls is spent in ``Event.wait(interval)``, so setting the event returns
    within microseconds instead of after a full ``interval``.

    ``on_state`` is invoked on every state *change* (including the first observed
    state) so a GUI can relabel its dialog.  It runs on the calling worker thread,
    so a Qt caller must marshal it with a signal rather than touch widgets.

    Timeout is wall-clock and monotonic; hitting it returns
    :attr:`QrcodeState.EXPIRED`.
    """
    deadline = time.monotonic() + max(float(timeout), 0.0)
    last_state: QrcodeState | None = None

    def announce(state: QrcodeState) -> QrcodePollResult | None:
        nonlocal last_state
        if state is not last_state:
            last_state = state
            if on_state is not None:
                on_state(state)
        return None

    while True:
        if cancel_event is not None and cancel_event.is_set():
            announce(QrcodeState.CANCELLED)
            logger.info("[qrcode] 用户取消了扫码登录。")
            return QrcodePollResult(state=QrcodeState.CANCELLED, message="cancelled by caller")
        if time.monotonic() >= deadline:
            announce(QrcodeState.EXPIRED)
            logger.info("[qrcode] 扫码登录等待超时。")
            return QrcodePollResult(state=QrcodeState.EXPIRED, message="wait timeout elapsed")

        result = poll_qrcode(client, session)
        announce(result.state)
        if result.is_final:
            return result

        # Sleep last: the loop head re-checks cancel and deadline right after.
        _sleep(max(float(interval), 0.0), cancel_event)


def _sleep(seconds: float, cancel_event: threading.Event | None) -> None:
    """Wait ``seconds``, cut short as soon as ``cancel_event`` is set."""
    if cancel_event is not None:
        cancel_event.wait(seconds)
        return
    if seconds > 0:
        time.sleep(seconds)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def _register_secrets(client: Any, secrets: tuple[str, ...]) -> None:
    """Teach the client which fresh values it must never log.

    ``register_secret`` (client.py:375) exists precisely for this: the qrcode URL
    and the cookies it yields are values the client never saw go by itself.
    Guarded with ``getattr`` so a minimal stub client stays usable.
    """
    register = getattr(client, "register_secret", None)
    if not callable(register):
        return
    for secret in secrets:
        register(secret)


__all__ = [
    "APP_KEY",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_WAIT_TIMEOUT_SECONDS",
    "QRCODE_AUTH_CODE_URL",
    "QRCODE_POLL_URL",
    "QRCODE_TTL_SECONDS",
    "QrcodePollResult",
    "QrcodeSession",
    "QrcodeState",
    "poll_qrcode",
    "request_qrcode",
    "wait_for_scan",
]
