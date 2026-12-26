"""Cookie-authenticated bilibili member-center client (upload + submit).

Ported from biliup ``biliup/plugins/bili_webup.py`` (MIT, Copyright (c) 2019 ForgQi).
Upstream: https://github.com/biliup/biliup
License text: THIRD_PARTY_LICENSES/biliup-MIT.txt

Local changes
-------------
Removed:

* ``BiliWeb`` (:43) -- a recording-plugin wrapper that reads live-stream context
  (``self.data["url"]``, ``format_title``); LinguaForge has no such context.
* ``login_by_password`` (:309), ``get_key`` (:364) and ``sign`` (:361), which drops
  the ``rsa`` dependency to zero -- this module must never import ``rsa``.
* ``send_sms`` (:280) / ``login_by_sms`` (:299) / ``get_qrcode`` (:207) /
  ``login_by_qrcode`` (:221): only cookie login is supported in this release.
* ``cos`` (:485) and ``kodo`` (:559): dead code, already commented out of the
  dispatch table at :440-445.  Dropping them also drops ``xml.etree.ElementTree``.
* ``submit_client`` (:711): needs an ``access_token`` that the cookie path never has.
* ``login`` (:249) / ``load`` (:264) / ``store`` (:273): credential persistence moved
  to ``media_sink/bili/credential.py``.  ``persistence_path`` (:198) and the
  ``app_key`` / ``appsec`` pair (:179-183) are gone with them.
* the SEASON management block (:796-967): deferred.
* the ``Data`` dataclass (:980): replaced by ``media_sink.models.ArchiveMeta`` plus
  the explicit :func:`build_submit_payload` mapping below.
* the PIL crop at the head of ``cover_up`` (:733-746): cropping is done by
  ``media_sink/cover_builder.py`` with ffmpeg, so Pillow is never imported here.

Four behavioural patches (each marked ``PATCH n`` at its site):

1. Progress reporting.  Upstream's chunk callbacks only ``sys.stdout.write`` a
   carriage-returned line (:620-621), invisible to a GUI.  ``upload_file`` /
   ``upos`` / ``_upload`` now take ``on_progress`` and emit a
   ``media_sink.models.UploadProgress`` after every chunk that lands.
2. Cancellation.  Upstream's ``while True`` chunk pump (:655) has no interruption
   point.  A ``threading.Event`` is now checked at the head of every iteration and
   raises ``media_sink.errors.CancelledError``.
3. Silent retry exhaustion, fixed in two places -- see the ``PATCH 3`` comments in
   ``_upload`` (upstream :665-675) and ``upos`` (upstream :637-648).
4. ``print`` -> ``logging``, and every log line that could carry a cookie,
   ``bili_jct`` or ``X-Upos-Auth`` value goes through ``core.redaction.redact_text``.

Only one new third-party dependency is introduced relative to the rest of the
project: ``aiohttp``, required by ``_upload``.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import os
import re
import threading
import time
from os.path import basename, splitext
from typing import Any, Callable, Mapping
from urllib.parse import quote

import aiohttp
import requests
import requests.utils
from requests.adapters import HTTPAdapter, Retry

from core.redaction import redact_text

from ..errors import (
    BiliUploadError,
    CancelledError,
    ChunkUploadFailedError,
    CookieInvalidError,
    CoverFailedError,
    NetworkError,
    PreuploadFailedError,
    SubmitAmbiguousError,
    SubmitRejectedError,
    UploadFailedError,
    UploadIncompleteError,
    VideoNotFoundError,
    VideoUnreadableError,
    classify_bili_response,
)
from ..models import ArchiveMeta, UploadProgress, tags_to_payload

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Endpoints.  bilibili's member-center APIs are undocumented and change without
# notice, so every URL the module talks to is collected here.
# --------------------------------------------------------------------------- #
#: upstream :201
TAG_CHECK_URL = "https://member.bilibili.com/x/vupre/web/topic/tag/check"
#: upstream :241
ARCHIVE_PRE_URL = "https://member.bilibili.com/x/vupre/web/archive/pre"
#: upstream :246, :686 -- http in upstream, https here.
MYINFO_URL = "https://api.bilibili.com/x/space/myinfo"
#: upstream :356
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
#: upstream :376
PREUPLOAD_PROBE_URL = "https://member.bilibili.com/preupload?r=probe"
#: upstream :463
PREUPLOAD_URL = "https://member.bilibili.com/preupload"
#: upstream :683
GEETEST_PRE_ADD_URL = "https://member.bilibili.com/x/geetest/pre/add"
#: upstream :708
SUBMIT_WEB_URL = "https://member.bilibili.com/x/vu/web/add"
#: upstream :748
COVER_UP_URL = "https://member.bilibili.com/x/vu/web/cover/up"
#: upstream :771
RECOMMEND_TAGS_URL = "https://member.bilibili.com/x/web/archive/tags"

#: upstream :188-190
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/63.0.3239.108"
)
DEFAULT_REFERER = "https://www.bilibili.com/"

#: Timeout of the submit POST, split into its two phases on purpose.
#:
#: A single ``timeout=5`` (the upstream value, and what this module used to pass)
#: conflates two failures with opposite consequences: failing to *connect* means
#: the archive was never submitted and a retry is free, while timing out while
#: *waiting for the response* means the server may already have accepted it.  The
#: read budget is generous because ``/x/vu/web/add`` is the one call that must not
#: be abandoned early -- a slow partition review queue is not a reason to leave the
#: outcome unknown.
SUBMIT_CONNECT_TIMEOUT_SECONDS = 10
SUBMIT_READ_TIMEOUT_SECONDS = 120

#: Exception type names that prove the TCP connection was never established, i.e.
#: that no byte of the submit request reached bilibili.  Matched by name through
#: the ``__cause__``/``__context__`` chain because ``requests`` collapses every
#: connection-phase failure of urllib3 into one ``ConnectionError``.
_NEVER_SENT_CAUSE_NAMES = frozenset(
    {
        "ConnectTimeout",
        "ConnectTimeoutError",
        "NewConnectionError",
        "NameResolutionError",
        "gaierror",
        "ConnectionRefusedError",
    }
)

#: Hard-coded upload endpoints, upstream :408-435.  ``preferred_upos_cdn`` is only
#: set for the four lines upstream rewrites the assigned endpoint for (:471-482).
_LINE_PRESETS: dict[str, tuple[dict[str, str], str | None]] = {
    "bda2": (
        {
            "os": "upos",
            "query": "upcdn=bda2&probe_version=20221109",
            "probe_url": "//upos-cs-upcdnbda2.bilivideo.com/OK",
        },
        "bda2",
    ),
    "cs-bda2": (
        {
            "os": "upos",
            "query": "upcdn=bda2&probe_version=20221109",
            "probe_url": "//upos-cs-upcdnbda2.bilivideo.com/OK",
        },
        "bda2",
    ),
    "bldsa": (
        {
            "os": "upos",
            "query": "upcdn=bldsa&probe_version=20221109",
            "probe_url": "//upos-cs-upcdnbldsa.bilivideo.com/OK",
        },
        "bldsa",
    ),
    "tx": (
        {
            "os": "upos",
            "query": "upcdn=tx&probe_version=20221109",
            "probe_url": "//upos-cs-upcdntx.bilivideo.com/OK",
        },
        "tx",
    ),
    "txa": (
        {
            "os": "upos",
            "query": "upcdn=txa&probe_version=20221109",
            "probe_url": "//upos-cs-upcdntxa.bilivideo.com/OK",
        },
        "txa",
    ),
    "alia": (
        {
            "os": "upos",
            "query": "upcdn=alia&probe_version=20221109",
            "probe_url": "//upos-cs-upcdnalia.bilivideo.com/OK",
        },
        "alia",
    ),
    "estx": (
        {
            "os": "upos",
            "query": "probe_version=20250923&upcdn=estx&zone=cs",
            "probe_url": "//e17962d5cstx.esheep.com/OK",
        },
        None,
    ),
    "akbd": (
        {
            "os": "upos",
            "query": "probe_version=20250923&upcdn=akbd&zone=cs",
            "probe_url": "//bb27c891csbd.aikobo.cn/OK",
        },
        None,
    ),
}

#: upstream :473 -- the only endpoint shape whose CDN token may be rewritten.
_BDA2_ENDPOINT_RE = re.compile(r"//upos-(sz|cs)-upcdnbda2\.bilivideo\.com")

#: Progress phases reported through ``UploadProgress.phase``.
PHASE_UPLOAD = "upload"
PHASE_MERGE = "merge"

#: Per-chunk retry budget, upstream :665 (``for i in range(10)``).
CHUNK_RETRY_ATTEMPTS = 10
#: Merge retry budget, upstream :638 (``while attempt <= 5``).
MERGE_RETRY_ATTEMPTS = 5
#: Upstream sleeps 15s between merge retries (:648).
MERGE_RETRY_SLEEP_SECONDS = 15


def _safe_response_status(response: Any) -> dict[str, Any]:
    """Return only fixed, non-credential status fields for logging.

    Verbatim from upstream :31.  Allow-listing the loggable keys, rather than
    redacting a whole response body after the fact, is the safer default: an
    unknown new field can never leak because it was never selected.
    """
    if not isinstance(response, dict):
        return {"type": type(response).__name__}
    return {key: response[key] for key in ("code", "OK") if key in response}


def _unreadable_submit_shape(parsed: Any) -> str:
    """Why ``parsed`` cannot be read as a submit business result, or ``""``.

    Only used by the one non-idempotent call, so the bar is deliberately high:
    the caller may only continue when the response *proves* what the server did.
    A ``bool`` is rejected as a ``code`` on purpose -- ``True == 1`` and
    ``False == 0`` would otherwise make ``json`` literals ``true``/``false`` read
    as "rejected with code 1" and "accepted".
    """
    if not isinstance(parsed, Mapping):
        return f"submit response is not a JSON object: {type(parsed).__name__}"
    if "code" not in parsed:
        return "submit response has no code field"
    code = parsed["code"]
    if isinstance(code, bool) or not isinstance(code, int):
        return f"submit response code is not an integer: {type(code).__name__}"
    return ""


def _require_positive_chunk_size(value: Any) -> int:
    """Validate ``preupload``'s ``chunk_size`` (B-10).

    A missing / zero / non-numeric ``chunk_size`` used to survive all the way into
    ``_upload``, where ``file.read(0)`` returns ``b""`` -- read as EOF, so every
    worker returned immediately, ``parts`` stayed empty and the merge request went
    out for an empty file.  The preupload completeness check only looked at
    ``endpoint`` and ``upos_uri``; ``chunk_size`` is just as load-bearing.
    """
    try:
        chunk_size = int(value)
    except (TypeError, ValueError):
        raise PreuploadFailedError(
            f"preupload response carried an unusable chunk_size: {value!r}"
        ) from None
    if chunk_size <= 0:
        raise PreuploadFailedError(
            f"preupload response carried an unusable chunk_size: {value!r}"
        )
    return chunk_size


def build_submit_payload(
    meta: ArchiveMeta,
    *,
    videos: list[dict[str, Any]],
    cover_url: str,
) -> dict[str, Any]:
    """Build the ``/x/vu/web/add`` JSON body from an ``ArchiveMeta``.

    Upstream posts ``json=asdict(self.video)`` (:709) where ``self.video`` is the
    ``Data`` dataclass (:980).  ``ArchiveMeta`` deliberately carries no transport
    state, so the three submission-only fields (``cover``, ``videos``,
    ``subtitle``) are injected here instead.

    Field-by-field correspondence with upstream ``Data``:

    ==================  ===============================================================
    payload key         upstream origin
    ==================  ===============================================================
    ``copyright``       ``Data.copyright`` :985 -- ``meta.copyright``
    ``source``          ``Data.source`` :986 -- ``meta.source``; only meaningful when
                        ``copyright == 2``
    ``tid``             ``Data.tid`` :987 -- ``meta.tid``
    ``cover``           ``Data.cover`` :988, set at :143 from ``cover_up()``; supplied
                        here as ``cover_url``
    ``title``           ``Data.title`` :989 -- ``meta.title``
    ``desc_format_id``  ``Data.desc_format_id`` :990 -- upstream never assigns it, so
                        the dataclass default ``0`` is the only value ever sent
    ``desc``            ``Data.desc`` :991 -- ``meta.desc``
    ``dynamic``         ``Data.dynamic`` :992 -- ``meta.dynamic``
    ``subtitle``        ``Data.subtitle`` :993, built in ``__post_init__`` :1004 as
                        ``{"open": int(open_subtitle), "lan": ""}``
    ``tag``             ``Data.tag`` :994 / ``set_tag`` :1017 -- comma-joined via
                        ``media_sink.models.tags_to_payload``
    ``videos``          ``Data.videos`` :995 / ``append`` :1020 -- the dicts returned
                        by ``upos`` :643 (``title`` / ``filename`` / ``desc``)
    ``dtime``           ``Data.dtime`` :996 -- passed through unchanged; the <4h rule
                        of ``__post_init__`` :1005 already ran in
                        ``normalize_archive_meta``
    ==================  ===============================================================

    ``interactive`` / ``no_reprint`` / ``charging_pay`` stay out: upstream keeps
    them commented (:999-1001), so no verified payload shape exists.
    """
    return {
        "copyright": meta.copyright,
        "source": meta.source,
        "tid": meta.tid,
        "cover": cover_url,
        "title": meta.title,
        "desc_format_id": 0,
        "desc": meta.desc,
        "dynamic": meta.dynamic,
        "subtitle": {"open": int(meta.open_subtitle), "lan": ""},
        "tag": tags_to_payload(meta.tags),
        "videos": list(videos),
        "dtime": meta.dtime,
    }


class BiliBiliClient:
    """Upstream ``BiliBili`` (:177), minus password/SMS/QR login and persistence.

    Renamed from ``BiliBili`` only to read sensibly as ``bili.client.BiliBiliClient``;
    every method below keeps its upstream name so future upstream diffs stay
    readable.  Unlike upstream the client holds no ``Data`` instance -- submission
    metadata is passed in per call, which keeps the client stateless apart from the
    HTTP session and the negotiated upload line.
    """

    def __init__(self) -> None:
        # upstream :184-198, minus app_key/appsec (password login only) and
        # persistence_path (credential.py owns on-disk state now).
        self._session = requests.Session()
        self._session.mount("https://", HTTPAdapter(max_retries=Retry(total=5)))
        self._session.headers.update(
            {
                "user-agent": DEFAULT_USER_AGENT,
                "referer": DEFAULT_REFERER,
                "connection": "keep-alive",
            }
        )
        self._bili_jct: str | None = None
        # B-13: a set, not a list.  Redaction only asks "is this value a secret",
        # never "in what order were they learned", and a set keeps the redaction
        # cost bounded when one client is reused for several uploads (each `upos`
        # used to append one more UpOS token that was never removed).
        #: Values that must never reach a log line verbatim.
        self._secrets: set[str] = set()
        self._auto_os: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # PATCH 4 support: redaction
    # ------------------------------------------------------------------ #
    def _redact(self, text: str, *extra_secrets: str | None) -> str:
        """Strip known credential values before anything is logged.

        ``core.redaction.redact_text`` also applies generic pattern matching, but
        the strongest guarantee comes from feeding it the concrete values we are
        holding (session cookies, ``bili_jct``, ``X-Upos-Auth`` tokens) -- those
        never have to be guessed from their shape.
        """
        return redact_text(text, extra_secrets=(*self._secrets, *extra_secrets))

    # ------------------------------------------------------------------ #
    # Session / login
    # ------------------------------------------------------------------ #
    def login_by_cookies(self, cookies: Mapping[str, str]) -> dict[str, Any]:
        """Attach a flat ``name -> value`` cookie mapping and verify it via ``/nav``.

        Upstream (:350) accepts the nested password-login response and unwraps
        ``cookie['cookie_info']['cookies']`` itself (:352).  Here the client only
        ever accepts the flat mapping; adapting the various stored shapes is
        ``media_sink/bili/credential.py``'s job, and keeping that out of the client
        avoids a circular import and keeps this class unit-testable offline.
        """
        cookies_dict = {str(name): str(value) for name, value in cookies.items()}
        if not cookies_dict:
            raise CookieInvalidError("empty cookie mapping")
        requests.utils.add_dict_to_cookiejar(self._session.cookies, cookies_dict)
        self._secrets.update(value for value in cookies_dict.values() if value)
        if "bili_jct" in cookies_dict:
            self._bili_jct = cookies_dict["bili_jct"]

        data = self._get_json(NAV_URL, timeout=5)
        if data.get("code") != 0:
            # PATCH 4: upstream raises a bare RuntimeError here (:358).
            error = classify_bili_response(int(data.get("code", -1)), str(data.get("message", "")))
            if isinstance(error, UploadFailedError):
                error = CookieInvalidError(error.detail)
            raise error
        # PATCH 4: upstream `print('使用cookies上传')` (:359).
        logger.info("cookie login accepted: %s", _safe_response_status(data))
        return data

    @property
    def is_logged_in(self) -> bool:
        return self._bili_jct is not None

    # ------------------------------------------------------------------ #
    # Extension surface
    # ------------------------------------------------------------------ #
    # Phase-3 features (qrcode login, season management, archive editing) live
    # in sibling modules so this file keeps its one-to-one correspondence with
    # upstream's bili_webup.py and stays diffable against it.  They need exactly
    # three things from an authenticated client, exposed here as public API so
    # no sibling has to reach into `_session` / `_bili_jct` / `_request_json`.

    @property
    def csrf(self) -> str:
        """The ``bili_jct`` cookie, which every state-changing endpoint requires.

        Empty string when not logged in -- callers should check
        :attr:`is_logged_in` first rather than sending an empty csrf.
        """
        return self._bili_jct or ""

    def request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """Authenticated JSON request with this module's error classification.

        Public wrapper over the same path every method here uses, so sibling
        modules inherit the transport-error translation instead of re-inventing
        it (and re-introducing the raw ``requests`` exceptions upstream leaks).
        """
        return self._request_json(method, url, **kwargs)

    def register_secret(self, value: str | None) -> None:
        """Mark a value as never-log, for secrets a sibling module obtains.

        The qrcode login flow, for instance, receives fresh cookies that this
        client never saw go by.
        """
        if value:
            self._secrets.add(value)

    def tid_archive(self, cookies: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Partition tree for the submission form (upstream :239)."""
        if cookies:
            requests.utils.add_dict_to_cookiejar(self._session.cookies, dict(cookies))
        return self._get_json(ARCHIVE_PRE_URL, timeout=15)

    def myinfo(self, cookies: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Account info used for the form header and the weight check (upstream :244)."""
        if cookies:
            requests.utils.add_dict_to_cookiejar(self._session.cookies, dict(cookies))
        return self._get_json(MYINFO_URL, timeout=15)

    # ------------------------------------------------------------------ #
    # Tags
    # ------------------------------------------------------------------ #
    def check_tag(self, tag: str) -> bool:
        """Whether the member center accepts a single tag (upstream :200)."""
        response = self._get_json(TAG_CHECK_URL, params={"tag": tag}, timeout=10)
        return response.get("code") == 0

    def get_tags(
        self,
        upvideo: Mapping[str, Any],
        typeid: str = "",
        desc: str = "",
        cover: str = "",
        groupid: int = 1,
        vfea: str = "",
    ) -> dict[str, Any]:
        """Officially recommended tags for an uploaded part (upstream :760)."""
        url = (
            f"{RECOMMEND_TAGS_URL}?"
            f"typeid={typeid}&title={quote(str(upvideo['title']))}&filename=filename"
            f"&desc={desc}&cover={cover}&groupid={groupid}&vfea={vfea}"
        )
        return self._get_json(url, timeout=5)

    # ------------------------------------------------------------------ #
    # Line probing
    # ------------------------------------------------------------------ #
    def probe(self) -> dict[str, Any] | None:
        """Time every advertised upload line and return the fastest (upstream :375)."""
        ret = self._get_json(PREUPLOAD_PROBE_URL, timeout=5)
        lines = ret.get("lines") or []
        logger.info("upload lines advertised: %s", len(lines))
        data, auto_os = None, None
        min_cost = 0.0
        if ret.get("probe", {}).get("get"):
            method = "get"
        else:
            method = "post"
            data = bytes(int(1024 * 0.1 * 1024))
        for line in lines:
            start = time.perf_counter()
            try:
                test = self._session.request(
                    method, f"https:{line['probe_url']}", data=data, timeout=30
                )
            except requests.RequestException as error:
                logger.warning("probe failed for a line: %s", type(error).__name__)
                continue
            cost = time.perf_counter() - start
            # PATCH 4: upstream `print(line['query'], cost)` (:389).
            logger.debug("probe %s => %.3fs", line.get("query"), cost)
            if test.status_code != 200:
                # B-09: upstream returns None here, which throws away every line
                # already timed successfully -- one broken CDN then made the whole
                # upload impossible instead of degrading to the remaining lines.
                # The RequestException branch above already used `continue`; this
                # branch is now consistent with it.
                logger.warning(
                    "probe line skipped, HTTP %s: %s", test.status_code, line.get("query")
                )
                continue
            if not min_cost or min_cost > cost:
                auto_os = line
                min_cost = cost
        if auto_os is None:
            return None
        auto_os["cost"] = min_cost
        return auto_os

    # ------------------------------------------------------------------ #
    # Upload
    # ------------------------------------------------------------------ #
    def upload_file(
        self,
        filepath: str,
        lines: str = "AUTO",
        tasks: int = 3,
        *,
        on_progress: Callable[[UploadProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Upload one local video file and return its part descriptor.

        Upstream :398.  bilibili advertises four storage backends (upos, kodo, gcs,
        bos); only ``upos`` is reachable from the web submit path, and upstream's
        ``cos`` / ``kodo`` branches are already commented out at :440-445, so this
        port keeps just the ``upos`` dispatch.

        PATCH 1/2: ``on_progress`` and ``cancel_event`` are threaded down into
        ``upos`` and ``_upload``.
        """
        _raise_if_cancelled(cancel_event)
        if not os.path.isfile(filepath):
            raise VideoNotFoundError(filepath)

        preferred_upos_cdn: str | None = None
        if not self._auto_os:
            preset = _LINE_PRESETS.get(lines)
            if preset is not None:
                self._auto_os = dict(preset[0])
                preferred_upos_cdn = preset[1]
            else:
                self._auto_os = self.probe()
            if not self._auto_os:
                raise PreuploadFailedError("no usable upload line was returned")
            logger.info(
                "line selected => %s: %s. time: %s",
                self._auto_os["os"],
                self._auto_os["query"],
                self._auto_os.get("cost"),
            )
        if self._auto_os["os"] != "upos":
            logger.error("unsupported upload backend: %s", self._auto_os["os"])
            raise PreuploadFailedError(f"unsupported upload backend: {self._auto_os['os']}")

        total_size = os.path.getsize(filepath)
        try:
            handle = open(filepath, "rb")
        except OSError as error:
            raise VideoUnreadableError(f"{filepath}: {error}") from error
        with handle as f:
            query = {
                "r": self._auto_os["os"],
                "profile": "ugcupos/bup",
                "ssl": 0,
                "version": "2.8.12",
                "build": 2081200,
                "name": f.name,
                "size": total_size,
            }
            ret = self._get_json(
                f"{PREUPLOAD_URL}?{self._auto_os['query']}", params=query, timeout=5
            )
            if not ret.get("endpoint") or not ret.get("upos_uri"):
                raise PreuploadFailedError(
                    f"preupload response was incomplete: {_safe_response_status(ret)}"
                )
            # B-10: `chunk_size` belongs to the same completeness check -- a zero or
            # unparsable value produces a silently empty "successful" upload.
            _require_positive_chunk_size(ret.get("chunk_size"))
            logger.debug(
                "preupload response accepted: storage=%s chunk_size=%s",
                self._auto_os["os"],
                ret.get("chunk_size"),
            )
            if preferred_upos_cdn:
                self._apply_preferred_cdn(ret, preferred_upos_cdn)
            return asyncio.run(
                self.upos(
                    f,
                    total_size,
                    ret,
                    tasks=tasks,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                )
            )

    @staticmethod
    def _apply_preferred_cdn(ret: dict[str, Any], preferred_upos_cdn: str) -> None:
        """Rewrite the assigned endpoint's CDN token (upstream :471-482)."""
        original_endpoint: str = ret["endpoint"]
        if not _BDA2_ENDPOINT_RE.match(original_endpoint):
            logger.warning(
                "assigned UpOS endpoint was never seen before, leaving it untouched: %s",
                original_endpoint,
            )
            return
        if not re.match(r"bda2", preferred_upos_cdn):
            logger.error("unrecognized preferred_upos_cdn: %s", preferred_upos_cdn)
            return
        new_endpoint = re.sub(r"upcdnbda2", f"upcdn{preferred_upos_cdn}", original_endpoint)
        logger.debug("preferred UpOS CDN %s: %s => %s", preferred_upos_cdn, original_endpoint, new_endpoint)
        ret["endpoint"] = new_endpoint

    async def upos(
        self,
        file: Any,
        total_size: int,
        ret: Mapping[str, Any],
        tasks: int = 3,
        *,
        on_progress: Callable[[UploadProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Chunked UPOS upload followed by a server-side merge (upstream :597).

        B-13: the UpOS token is a per-upload secret.  It is registered for
        redaction only for the duration of this call and dropped afterwards --
        including on failure -- so a reused client's secret set stays bounded
        instead of growing by one token per upload forever.
        """
        token = str(ret.get("auth")) if ret.get("auth") else ""
        newly_registered = bool(token) and token not in self._secrets
        if newly_registered:
            self._secrets.add(token)
        try:
            return await self._upos(
                file,
                total_size,
                ret,
                tasks=tasks,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        finally:
            if newly_registered:
                self._secrets.discard(token)

    async def _upos(
        self,
        file: Any,
        total_size: int,
        ret: Mapping[str, Any],
        tasks: int = 3,
        *,
        on_progress: Callable[[UploadProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """The upload itself; see :meth:`upos` for the secret-lifetime wrapper."""
        filename = file.name
        # B-10, defence in depth: `upload_file` already rejects a bad chunk_size at
        # the preupload check, but `upos` is public and reachable on its own.
        chunk_size = _require_positive_chunk_size(ret.get("chunk_size"))
        auth = ret["auth"]
        endpoint = ret["endpoint"]
        biz_id = ret["biz_id"]
        upos_uri = ret["upos_uri"]
        url = f"https:{endpoint}/{upos_uri.replace('upos://', '')}"
        headers = {"X-Upos-Auth": auth}
        # PATCH 4: `auth` is a bearer-equivalent upload token and it also travels in
        # the query string of every chunk PUT.  Register it as a known secret so no
        # log line -- ours or a redacted exception message -- can carry it.
        # (Registration itself happens in :meth:`upos`, which also removes it again.)

        upload_id = self._post_json(f"{url}?uploads&output=json", timeout=15, headers=headers)[
            "upload_id"
        ]

        parts: list[dict[str, Any]] = []
        chunks = math.ceil(total_size / chunk_size) if chunk_size else 0
        display_name = os.path.basename(filename)

        # PATCH 1: shared byte counter for progress reporting.
        #
        # No lock is needed.  All ``upload_chunk`` coroutines run on the single
        # thread of the ``asyncio.run`` event loop created by ``upload_file``, and
        # the read-modify-write below contains no ``await``, so the loop cannot
        # preempt between reading and writing ``uploaded``.  A ``threading.Lock``
        # here would only add cost without adding safety.
        uploaded = 0
        start = time.perf_counter()

        def report(size: int) -> None:
            nonlocal uploaded
            uploaded += size
            if on_progress is None:
                return
            elapsed = time.perf_counter() - start
            speed = uploaded / elapsed if elapsed > 0 else None
            remaining = max(total_size - uploaded, 0)
            on_progress(
                UploadProgress(
                    phase=PHASE_UPLOAD,
                    percent=(uploaded / total_size * 100) if total_size else None,
                    uploaded_bytes=uploaded,
                    total_bytes=total_size,
                    speed_bytes_per_second=speed,
                    eta_seconds=(remaining / speed) if speed else None,
                    filename=display_name,
                )
            )

        async def upload_chunk(session: aiohttp.ClientSession, chunks_data: bytes, params: dict) -> None:
            async with session.put(
                url, params=params, raise_for_status=True, data=chunks_data, headers=headers
            ):
                parts.append({"partNumber": params["chunk"] + 1, "eTag": "etag"})
                # PATCH 1: replaces upstream's `sys.stdout.write` (:620-621).
                # Reported only after the PUT succeeded, so the counter can never
                # run ahead of what the server actually holds.
                report(params["size"])

        await self._upload(
            {"uploadId": upload_id, "chunks": chunks, "total": total_size},
            file,
            chunk_size,
            upload_chunk,
            tasks=tasks,
            cancel_event=cancel_event,
        )
        cost = time.perf_counter() - start

        if on_progress is not None:
            on_progress(
                UploadProgress(
                    phase=PHASE_MERGE,
                    percent=100.0,
                    uploaded_bytes=uploaded,
                    total_bytes=total_size,
                    filename=display_name,
                )
            )

        p = {
            "name": filename,
            "uploadId": upload_id,
            "biz_id": biz_id,
            "output": "json",
            "profile": "ugcupos/bup",
        }
        last_detail = ""
        attempt = 0
        while attempt <= MERGE_RETRY_ATTEMPTS:  # giving up loses all uploaded bytes
            _raise_if_cancelled(cancel_event)
            try:
                # B-11: `parts` is appended to in completion order by the concurrent
                # workers.  The server does not appear to check the order today, but
                # relying on that is relying on undeclared behaviour -- submit it
                # sorted by partNumber, which costs nothing.
                r = self._session.post(
                    url,
                    params=p,
                    json={"parts": sorted(parts, key=lambda item: item["partNumber"])},
                    headers=headers,
                    timeout=15,
                ).json()
                if r.get("OK") == 1:
                    logger.info(
                        "%s uploaded >> %.2fMB/s",
                        display_name,
                        total_size / 1000 / 1000 / cost if cost else 0.0,
                    )
                    return {
                        "title": splitext(display_name)[0],
                        "filename": splitext(basename(upos_uri))[0],
                        "desc": "",
                    }
                raise IOError(f"merge rejected: {_safe_response_status(r)}")
            except (IOError, ValueError, requests.RequestException) as error:
                last_detail = self._redact(f"{type(error).__name__}: {error}", str(auth))
                attempt += 1
                logger.info("merge request failed, retry %s/%s", attempt, MERGE_RETRY_ATTEMPTS)
                if attempt > MERGE_RETRY_ATTEMPTS:
                    break
                # B-06: an uninterruptible sleep here made 取消/关闭 wait up to
                # 5 x 15 s, because the only cancellation check is at the top of
                # the loop.  Waiting *on* the event cancels within milliseconds.
                _sleep_or_cancel(MERGE_RETRY_SLEEP_SECONDS, cancel_event)
        # PATCH 3 (upstream defect, fixed locally): upstream :637-648 falls out of
        # this loop and implicitly returns ``None``, so the caller happily appends a
        # ``None`` part descriptor and submits an archive with no video attached.
        raise UploadIncompleteError(
            f"UPOS merge failed after {MERGE_RETRY_ATTEMPTS} retries: {last_detail}"
        )

    @staticmethod
    async def _upload(
        params: dict[str, Any],
        file: Any,
        chunk_size: int,
        afunc: Callable[..., Any],
        tasks: int = 3,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Feed the file to ``tasks`` concurrent chunk uploaders (upstream :650).

        ``params`` is mutated in place and copied per chunk exactly as upstream
        does; that is safe for the same reason the progress counter is -- every
        mutation below happens between two ``await`` points on a single-threaded
        event loop.
        """
        params["chunk"] = -1

        async def upload_chunk() -> None:
            while True:
                # PATCH 2: upstream's `while True` (:655) has no interruption point,
                # so a cancelled upload kept pushing bytes until EOF.  Checking at
                # the head means an in-flight chunk finishes but no new one starts.
                _raise_if_cancelled(cancel_event)
                chunks_data = file.read(chunk_size)
                if not chunks_data:
                    return
                params["chunk"] += 1
                params["size"] = len(chunks_data)
                params["partNumber"] = params["chunk"] + 1
                params["start"] = params["chunk"] * chunk_size
                params["end"] = params["start"] + params["size"]
                clone = params.copy()
                last_error: BaseException | None = None
                for i in range(CHUNK_RETRY_ATTEMPTS):
                    try:
                        await afunc(session, chunks_data, clone)
                        break
                    except (asyncio.TimeoutError, aiohttp.ClientError) as error:
                        last_error = error
                        logger.error(
                            "retry chunk%s >> %s (%s)",
                            clone["chunk"],
                            i + 1,
                            type(error).__name__,
                        )
                else:
                    # PATCH 3 (upstream defect, fixed locally): upstream :665-675
                    # neither raises nor records anything once the 10 attempts are
                    # exhausted -- it simply moves on to the next chunk, producing a
                    # "successful" upload with a hole in it.
                    raise ChunkUploadFailedError(
                        f"chunk {clone['chunk']} failed after {CHUNK_RETRY_ATTEMPTS} "
                        f"attempts: {type(last_error).__name__}: {last_error}"
                    )

        async with aiohttp.ClientSession() as session:
            workers = [asyncio.ensure_future(upload_chunk()) for _ in range(tasks)]
            try:
                # ``return_exceptions=False`` on purpose: a cancel or an exhausted
                # chunk must abort the whole file rather than be collected as one
                # result among many.  gather re-raises the first exception at once
                # while the siblings are still running, so they are cancelled and
                # awaited below before the session (and its sockets) close.
                await asyncio.gather(*workers)
            finally:
                for worker in workers:
                    if not worker.done():
                        worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

    # ------------------------------------------------------------------ #
    # Cover
    # ------------------------------------------------------------------ #
    def cover_up(self, image_bytes: bytes) -> str:
        """Upload an already-cropped JPEG cover and return its URL (upstream :728).

        Upstream opens the file with Pillow and performs the 16:10 crop inline
        (:733-746).  Here the crop is done upstream of this call by
        ``media_sink/cover_builder.py`` using the bundled ffmpeg, so this method
        starts at the base64 POST (upstream :747) and Pillow is never imported.
        """
        if not image_bytes:
            raise CoverFailedError("empty cover image")
        response = self._session.post(
            url=COVER_UP_URL,
            data={
                "cover": b"data:image/jpeg;base64," + base64.b64encode(image_bytes),
                "csrf": self._bili_jct,
            },
            timeout=30,
        )
        try:
            res = response.json()
        except ValueError as error:
            raise CoverFailedError(self._redact(str(error))) from error
        if res.get("data") is None:
            raise CoverFailedError(f"cover upload failed: {_safe_response_status(res)}")
        return str(res["data"]["url"])

    # ------------------------------------------------------------------ #
    # Submit
    # ------------------------------------------------------------------ #
    def submit(self, payload: Mapping[str, Any], submit_api: str | None = "web") -> dict[str, Any]:
        """Submit one archive (upstream :680).

        Upstream reads the payload off ``self.video``; here it is passed in, built
        by :func:`build_submit_payload`.  The ``submit_api is None`` branch keeps
        upstream's user-weight probe (:685-695) even though it always resolves to
        the web API, because the log line is useful when a submission is throttled.
        """
        try:
            self._session.get(GEETEST_PRE_ADD_URL, timeout=5)
        except requests.RequestException as error:
            # Upstream ignores this call's result entirely; a failure here must not
            # abort a submission that would otherwise succeed.
            logger.debug("geetest pre-add failed: %s", type(error).__name__)

        if submit_api is None:
            total_info = self.myinfo()
            data = total_info.get("data")
            if data is None:
                logger.error("myinfo returned no data: %s", _safe_response_status(total_info))
            else:
                user_weight = 2 if data["level"] > 3 and data["follower"] > 1000 else 1
                logger.info("user weight: %s", user_weight)
            submit_api = "web"

        if submit_api != "web":
            raise UploadFailedError(f"unsupported submit api: {submit_api}")

        ret = self.submit_web(payload)
        if ret.get("code") != 0:
            logger.error("web submit rejected: %s", _safe_response_status(ret))
            # PATCH 4: upstream raises a bare RuntimeError carrying the raw response
            # (:701); classify it into an actionable, code-carrying error instead.
            error = classify_bili_response(int(ret.get("code", -1)), str(ret.get("message", "")))
            if isinstance(error, UploadFailedError):
                error = SubmitRejectedError(error.detail)
            raise error
        logger.info("submit accepted: %s", _safe_response_status(ret))
        return ret

    def submit_web(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """POST the archive to the web member API (upstream :706).

        The only non-idempotent call in this module, and therefore the only one
        whose transport failures are classified by *phase* rather than lumped
        together: a connection that never came up is a plain
        :class:`NetworkError` the caller may retry, while anything that happened
        after the request went out is a :class:`SubmitAmbiguousError` -- the
        archive may already exist and only the user can tell.

        The same rule applies to the *body*: a response that parses as JSON but
        is not a complete business result (not an object, no ``code``, or a
        non-integer ``code``) proves nothing either, so it is ambiguous rather
        than a plain, retryable failure.
        """
        logger.info("submitting via the web member api")
        try:
            response = self._session.post(
                SUBMIT_WEB_URL,
                params={"csrf": self._bili_jct},
                timeout=(SUBMIT_CONNECT_TIMEOUT_SECONDS, SUBMIT_READ_TIMEOUT_SECONDS),
                json=dict(payload),
            )
        except requests.RequestException as error:
            raise self._submit_transport_error(error) from error
        try:
            parsed = response.json()
        except (ValueError, requests.RequestException) as error:
            # Reaching this line means we are holding a response object, so the
            # request provably left this machine and the server answered it --
            # the archive may already exist.  Both failure modes below are
            # therefore ambiguous, never :class:`SubmitRejectedError` (which
            # offers the user a one-click retry and would publish twice):
            #
            # * ``ValueError`` -- the body is not JSON at all, e.g. a gateway's
            #   HTML error page in front of an ``/x/vu/web/add`` that was already
            #   accepted.  Note ``requests.exceptions.JSONDecodeError`` subclasses
            #   *both* ``ValueError`` and ``RequestException``, which is why the
            #   two are caught together rather than in ordered branches.
            # * ``RequestException`` -- the body died while being read
            #   (non-streaming, so this surfaces inside ``.json()``): the server
            #   did answer, we just never saw what it said.
            #
            # Request-preparation failures cannot land here; they are raised by
            # ``.post()`` above and keep their phase-based classification.
            raise SubmitAmbiguousError(
                detail=self._redact(
                    f"HTTP {response.status_code}: {type(error).__name__}: {error}"
                )
            ) from error

        # "Parsed as JSON" is not "is a business result".  ``[]``, ``null``, a
        # bare string, an object without ``code`` and an object whose ``code`` is
        # not an integer are all *syntactically* fine and all leave this method
        # unable to prove the submission was rejected.  Returning them lets
        # ``submit`` fall into ``ret.get(...)``/``int(...)`` and surface an
        # ordinary, retryable failure -- on the one call in the whole flow that
        # must never be retried blind.  Anything we cannot read as a complete
        # business result is therefore ambiguous, exactly like an unreadable body.
        shape = _unreadable_submit_shape(parsed)
        if shape:
            raise SubmitAmbiguousError(
                detail=self._redact(f"HTTP {response.status_code}: {shape}")
            )
        return dict(parsed)

    def _submit_transport_error(self, error: requests.RequestException) -> BiliUploadError:
        """Classify a submit transport failure as retryable or ambiguous.

        Errs towards ambiguous: a wrong "safe to retry" verdict publishes the
        user's video twice, while a wrong "go check first" verdict costs them one
        look at the creator centre.
        """
        detail = self._redact(f"{type(error).__name__}: {error}")
        if _submit_never_reached_server(error):
            return NetworkError(detail=detail)
        return SubmitAmbiguousError(detail=detail)

    # ------------------------------------------------------------------ #
    # HTTP helpers
    # ------------------------------------------------------------------ #
    def _get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("get", url, **kwargs)

    def _post_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("post", url, **kwargs)

    def _request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """One place where transport failures become classified errors.

        Upstream lets ``requests`` exceptions and ``JSONDecodeError`` escape raw;
        every caller in this module goes through here instead so the GUI always
        receives a ``BiliUploadError`` with a recovery hint attached.
        """
        try:
            response = self._session.request(method, url, **kwargs)
        except requests.RequestException as error:
            raise NetworkError(detail=self._redact(f"{type(error).__name__}: {error}")) from error
        try:
            payload = response.json()
        except ValueError as error:
            raise UploadFailedError(
                self._redact(f"HTTP {response.status_code}: response was not JSON")
            ) from error
        if not isinstance(payload, dict):
            raise UploadFailedError(f"unexpected response type: {type(payload).__name__}")
        return payload

    # ------------------------------------------------------------------ #
    # Lifecycle (upstream :969-977)
    # ------------------------------------------------------------------ #
    def __enter__(self) -> "BiliBiliClient":
        return self

    def __exit__(self, e_t: Any, e_v: Any, t_b: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close all adapters and as such the session."""
        self._session.close()


def _iter_error_chain(error: BaseException) -> Any:
    """Walk ``__cause__``/``__context__``, guarding against a cyclic chain."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _submit_never_reached_server(error: BaseException) -> bool:
    """``True`` only when the submit request provably never left this machine.

    Anything else -- a read timeout, a reset mid-response, an exception type this
    function does not recognise -- has to be treated as "maybe published".
    """
    if isinstance(error, requests.ReadTimeout):
        return False
    if isinstance(
        error,
        (
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidURL,
            requests.exceptions.URLRequired,
        ),
    ):
        # Raised while preparing the request; no socket was ever opened.
        return True
    if isinstance(error, requests.ConnectTimeout):
        return True
    if isinstance(error, requests.ConnectionError):
        return any(
            type(item).__name__ in _NEVER_SENT_CAUSE_NAMES
            for item in _iter_error_chain(error)
        )
    return False


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    """PATCH 2: the single cancellation check point.

    Semantics match ``gui/online_video_queue.py``'s ``DownloadWorker.cancel()``:
    the worker sets a ``threading.Event`` and the service raises ``CancelledError``
    at its next check point, which the queue then reports as a cancellation rather
    than a failure.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()


def _sleep_or_cancel(seconds: float, cancel_event: threading.Event | None) -> None:
    """Sleep, but wake up (and raise) the moment cancellation is requested.

    ``Event.wait`` returns ``True`` only when the flag is set, so it doubles as
    the check point ``_raise_if_cancelled`` provides at the top of a loop --
    without leaving the caller stuck inside a plain ``time.sleep``.
    """
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise CancelledError()


__all__ = [
    "ARCHIVE_PRE_URL",
    "CHUNK_RETRY_ATTEMPTS",
    "COVER_UP_URL",
    "GEETEST_PRE_ADD_URL",
    "MERGE_RETRY_ATTEMPTS",
    "MYINFO_URL",
    "NAV_URL",
    "PHASE_MERGE",
    "PHASE_UPLOAD",
    "PREUPLOAD_PROBE_URL",
    "PREUPLOAD_URL",
    "RECOMMEND_TAGS_URL",
    "SUBMIT_CONNECT_TIMEOUT_SECONDS",
    "SUBMIT_READ_TIMEOUT_SECONDS",
    "SUBMIT_WEB_URL",
    "TAG_CHECK_URL",
    "BiliBiliClient",
    "build_submit_payload",
]
