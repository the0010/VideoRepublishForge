"""CC-subtitle (bcc) upload for the bilibili member center.

Unlike every other module in this package, this one has **no upstream**.  biliup
does not implement subtitle upload at all -- its ``Data.subtitle`` field
(``bili_webup.py:1004``, ``{"open": int(open_subtitle), "lan": ""}``, mirrored by
``client.build_submit_payload``) is only the submission-form toggle *"allow others
to help upload subtitles"*.  It carries no subtitle content, and neither does any
other field of ``/x/vu/web/add``.

The reason is architectural, not an omission: on bilibili, **submission and
subtitle upload are two decoupled interfaces**.  A subtitle can only be attached
to an archive that already exists *and* has finished transcoding, because the
endpoint addresses a video by its per-page ``cid``, which does not exist until
then.  So the flow is necessarily three steps, and no "submit with subtitles in
one shot" is possible at the protocol level:

    submit  ->  poll /x/web-interface/view until pages[].cid appears  ->  draft/save

Provenance and trust level
--------------------------
:data:`SUBTITLE_DRAFT_SAVE_URL` is **reverse-engineered**.  It has never been part
of ``bilibili-API-collect``.  The parameter shape below follows the only
still-maintained public reference, ``FXTD-ODYSSEY/bilibili-subtile-uploader``
(MIT), which is where the ``oid``/``lan``/``data``/``type``/``sign``/``submit``
spelling comes from.  Treat this module the way ``seasons.py`` asks to be treated:
the request shape is reproduced as that reference sends it, and any field here may
change without notice.

Known sharp edges, all of which this module handles explicitly:

* ``oid`` is the **cid**, not the ``aid``.  Passing an aid is accepted by the
  server and then silently attaches the subtitle to nothing.
* ``cid`` is unavailable (or provisional) until transcoding finishes -- hence
  :func:`wait_for_cid` rather than a single read.
* ``lan`` takes **bare ISO 639-1 codes, not BCP-47**.  This is the single most
  common way to get this endpoint wrong, and the FXTD reference documents it
  incorrectly as ``zh-CN``.  Verified against a live archive on 2026-08-22:
  ``zh`` / ``en`` / ``ja`` / ``ko`` / ``zh-Hant`` are accepted; ``zh-CN``,
  ``zh-Hans``, ``zh-cn``, ``en-US`` and ``ai-zh`` are all rejected with
  ``79011 不合法的语言``.  Simplified Chinese is plain ``zh`` -- there is no
  ``zh-Hans``, even though ``zh-Hant`` exists for traditional.  The rejection is
  loud, not silent.
* bcc has a size ceiling.  Per-character timing (the "karaoke" style vtt import
  produces) blows past it easily; :data:`MAX_BCC_BYTES` fails loudly instead.
* A self-uploaded CC subtitle usually still needs to be published by hand in the
  creator center's subtitle manager.  ``submit=True`` here means "not a draft",
  not "visible to viewers".
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.redaction import redact_text

from ..errors import (
    CONTEXT_ARCHIVE,
    CancelledError,
    MetaInvalidError,
    UploadFailedError,
    classify_bili_response,
)
from .client import BiliBiliClient

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
#: Reverse-engineered; see the module docstring.  Form-encoded POST, not JSON.
SUBTITLE_DRAFT_SAVE_URL = "https://api.bilibili.com/x/v2/dm/subtitle/draft/save"

#: Same archive view ``seasons.get_video_info`` reads; re-declared so this module
#: does not depend on the season block.
VIDEO_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"

_READ_TIMEOUT = 10
_WRITE_TIMEOUT = 15

_MALFORMED_DETAIL = "subtitle response is malformed"

#: bcc is rejected somewhere above this size.  The exact server limit is unknown;
#: this is a conservative local guard so the failure is a clear Python error
#: instead of an opaque server rejection after a long upload.
MAX_BCC_BYTES = 2 * 1024 * 1024

#: Language codes verified as accepted by ``draft/save`` on 2026-08-22.
#:
#: ``zh`` / ``en`` / ``ja`` / ``ko`` / ``zh-Hant`` were probed directly and
#: returned ``code 0``; ``zh-CN`` / ``zh-Hans`` / ``zh-cn`` / ``en-US`` / ``ai-zh``
#: returned ``79011``.  The rest are the plausible ISO 639-1 siblings and are
#: **unverified** -- the server is the authority, and a wrong code is rejected
#: loudly, so an unlisted code is worth trying with ``allow_unknown_lan=True``.
VERIFIED_LANGUAGES = frozenset({"zh", "en", "ja", "ko", "zh-Hant"})

KNOWN_LANGUAGES = VERIFIED_LANGUAGES | frozenset(
    {"fr", "de", "es", "it", "ru", "pt", "ar", "th", "vi", "id", "ms"}
)

#: Codes that look right and are not.  Named so the error message can say why.
REJECTED_LANGUAGE_HINTS = {
    "zh-CN": "zh", "zh-Hans": "zh", "zh-cn": "zh", "zh-hans": "zh",
    "en-US": "en", "en-GB": "en", "en-us": "en",
    "zh-TW": "zh-Hant", "zh-HK": "zh-Hant", "ja-JP": "ja", "ko-KR": "ko",
}

#: Default bcc presentation block.  These are the values the FXTD reference emits;
#: bilibili's own player overrides most of them with the viewer's settings, so they
#: matter far less than the ``body`` array.
DEFAULT_STYLE: dict[str, Any] = {
    "font_size": 0.4,
    "font_color": "#FFFFFF",
    "background_alpha": 0.5,
    "background_color": "#9C27B0",
    "Stroke": "none",
}

#: ``location`` 2 == bottom-centre, the only value the reference ever sends.
_DEFAULT_LOCATION = 2

# ``1\n00:00:01,170 --> 00:00:07,810\ntext...``
_SRT_TIME_RE = re.compile(
    r"(?P<h1>\d+):(?P<m1>\d{1,2}):(?P<s1>\d{1,2})[,.](?P<ms1>\d{1,3})"
    r"\s*-->\s*"
    r"(?P<h2>\d+):(?P<m2>\d{1,2}):(?P<s2>\d{1,2})[,.](?P<ms2>\d{1,3})"
)


# --------------------------------------------------------------------------- #
# DTO
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class SubtitleCue:
    """One subtitle line, with times as **seconds** (bcc's unit, not milliseconds)."""

    start: float
    end: float
    content: str

    def to_bcc_entry(self) -> dict[str, Any]:
        return {
            "from": round(self.start, 3),
            "to": round(self.end, 3),
            "location": _DEFAULT_LOCATION,
            "content": self.content,
        }


# --------------------------------------------------------------------------- #
# srt -> cues -> bcc
# --------------------------------------------------------------------------- #
def parse_srt(text: str) -> tuple[SubtitleCue, ...]:
    """Parse SRT into cues, tolerating the sloppiness real .srt files carry.

    Handled: BOM, CRLF, blank-line runs, ``.``-instead-of-``,`` decimal separators,
    multi-line cue bodies (joined with ``\\n``), missing trailing blank line, and
    HTML-ish inline tags (``<i>``/``{\\an8}``), which bcc has no representation for
    and which would otherwise show up as literal text.

    Cues whose body is empty after stripping are dropped -- bilibili renders them
    as a blank subtitle box rather than nothing.
    """
    if text.startswith("﻿"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    cues: list[SubtitleCue] = []
    for block in re.split(r"\n{2,}", text):
        block = block.strip("\n")
        if not block:
            continue
        lines = block.split("\n")
        # Locate the timing line; the numeric index line above it is optional.
        timing_index = next(
            (i for i, line in enumerate(lines) if _SRT_TIME_RE.search(line)), None
        )
        if timing_index is None:
            continue
        match = _SRT_TIME_RE.search(lines[timing_index])
        assert match is not None  # guaranteed by the search above
        start = _srt_stamp_to_seconds(
            match.group("h1"), match.group("m1"), match.group("s1"), match.group("ms1")
        )
        end = _srt_stamp_to_seconds(
            match.group("h2"), match.group("m2"), match.group("s2"), match.group("ms2")
        )
        body = "\n".join(lines[timing_index + 1 :])
        body = _strip_markup(body).strip()
        if not body:
            continue
        if end < start:
            logger.warning("[subtitle] 跳过时间倒置的字幕块：%.3f -> %.3f", start, end)
            continue
        cues.append(SubtitleCue(start=start, end=end, content=body))
    return tuple(cues)


def _srt_stamp_to_seconds(hours: str, minutes: str, seconds: str, millis: str) -> float:
    # ``ms`` may be 1-3 digits; ".5" means 500ms, not 5ms.
    fraction = int(millis) / (10 ** len(millis))
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + fraction


def _strip_markup(text: str) -> str:
    text = re.sub(r"\{\\[^}]*\}", "", text)  # ASS override blocks, e.g. {\an8}
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", text)  # <i>, <b>, <font ...>
    return text


def cues_to_bcc(
    cues: Sequence[SubtitleCue], *, style: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Build the bcc document.  ``style`` overrides individual :data:`DEFAULT_STYLE` keys."""
    document = dict(DEFAULT_STYLE)
    if style:
        document.update(style)
    document["body"] = [cue.to_bcc_entry() for cue in cues]
    return document


def srt_to_bcc(text: str, *, style: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Convenience wrapper: :func:`parse_srt` then :func:`cues_to_bcc`."""
    cues = parse_srt(text)
    if not cues:
        raise MetaInvalidError(detail="字幕文件中没有解析出任何有效字幕行。")
    return cues_to_bcc(cues, style=style)


def load_srt_file(path: str) -> str:
    """Read an .srt, trying the encodings these files actually turn up in."""
    with open(path, "rb") as handle:
        raw = handle.read()
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise MetaInvalidError(detail=f"无法解码字幕文件（尝试过 utf-8/gb18030）：{path}")


# --------------------------------------------------------------------------- #
# cid discovery
# --------------------------------------------------------------------------- #
def get_archive_pages(client: BiliBiliClient, *, aid: int | None = None,
                      bvid: str = "") -> tuple[dict[str, Any], ...]:
    """Return the ``pages[]`` of an archive view, or ``()`` while transcoding.

    A freshly submitted archive answers this endpoint with ``code != 0`` (the
    archive is not public yet) or with a view that has no usable ``pages``.  Both
    are transient and are reported as "not ready" rather than as an error, so
    :func:`wait_for_cid` can keep polling.

    **Every** page of the view is returned, including one whose ``cid`` is still
    missing or zero.  Dropping those here used to make a half-transcoded
    multi-part archive indistinguishable from a finished single-part one -- the
    not-yet-ready parts simply vanished from the tuple and the caller attached
    subtitles to the subset that happened to be ready (N-08).  Judging readiness
    is :func:`wait_for_cid`'s job and it needs to see the whole view to do it.
    """
    # bvid first, deliberately.  Freshly submitted archives get a 15-digit aid
    # (e.g. 100000000000001) that this endpoint mishandles: querying by ``aid``
    # returned a *different* video's view twice in a row during the 2026-08-22
    # run, while ``bvid`` was stable and correct.  Attaching a subtitle to a cid
    # read out of the wrong video is silent and unrecoverable, so aid is only a
    # fallback for callers that genuinely have nothing else.
    params: dict[str, Any] = {}
    if bvid:
        params["bvid"] = bvid
    elif aid is not None:
        params["aid"] = aid
    else:
        raise MetaInvalidError(detail="查询稿件信息需要 aid 或 bvid。")

    response = client.request_json(
        "get", VIDEO_VIEW_URL, params=params, timeout=_READ_TIMEOUT
    )
    if not isinstance(response, Mapping) or _as_int(response.get("code")) != 0:
        logger.debug(
            "[subtitle] 稿件视图尚不可读：%s",
            redact_text(repr(_safe_response_status(response))),
        )
        return ()
    data = response.get("data")
    if not isinstance(data, Mapping):
        return ()
    pages = data.get("pages")
    if not isinstance(pages, Sequence) or isinstance(pages, (str, bytes)):
        return ()
    return tuple(page for page in pages if isinstance(page, Mapping))


def _complete_page_cids(pages: Sequence[Mapping[str, Any]]) -> tuple[int, ...] | None:
    """The cids of a view in which *every* page has one, else ``None``.

    ``None`` means "not ready", never "ready with fewer parts": a partial view is
    the reason :func:`wait_for_cid` keeps polling.
    """
    if not pages:
        return None
    cids: list[int] = []
    for page in pages:
        cid = _as_int(page.get("cid")) if isinstance(page, Mapping) else None
        if not cid or cid <= 0:
            return None
        cids.append(cid)
    return tuple(cids)


def wait_for_cid(
    client: BiliBiliClient,
    *,
    aid: int | None = None,
    bvid: str = "",
    timeout_seconds: float = 1800.0,
    poll_interval_seconds: float = 20.0,
    on_wait: Any = None,
    cancel_event: threading.Event | None = None,
) -> tuple[dict[str, Any], ...]:
    """Poll the archive view until it is *stably* complete, or time out.

    Two conditions, both required, and neither of them "the first non-empty
    answer" (N-08):

    * **Complete** -- every page of the view has a usable ``cid``.  A view whose
      later parts are still transcoding is not a smaller archive, it is the same
      archive seen too early, and posting subtitles then silently skips parts.
    * **Stable** -- two consecutive polls report the identical set of cids.  The
      ``cid`` is not merely absent before transcoding finishes, it can also be
      *replaced* when it does; a subtitle attached to the provisional id lands on
      an id that no longer exists, which fails silently and unrecoverably.

    Returns the pages of the second, confirming poll, so the caller addresses the
    ids that were still live one interval later.

    ``cancel_event`` is what makes the wait interruptible: ``on_wait`` is only
    consulted between polls, so a callback that raises still leaves the caller
    stuck inside a 20 s ``time.sleep``.  Both are supported -- ``on_wait`` stays
    for callers (and tests) that only have a callback.
    """
    deadline = time.monotonic() + timeout_seconds
    attempt = 0
    #: The cids of the last *complete* view, or ``None`` when the last poll was
    #: incomplete.  Equality with the next complete poll is what "stable" means.
    previous: tuple[int, ...] | None = None
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        attempt += 1
        pages = get_archive_pages(client, aid=aid, bvid=bvid)
        current = _complete_page_cids(pages)
        if current is not None and current == previous:
            logger.info(
                "[subtitle] 转码完成且 cid 连续两次一致，取得 %d 个分P。", len(pages)
            )
            return pages
        previous = current
        if time.monotonic() >= deadline:
            raise UploadFailedError(
                detail=(
                    f"等待转码超时（{timeout_seconds:.0f}s）："
                    "稿件仍未给出全部分P都就绪且连续两次一致的 cid。"
                    "字幕可以稍后单独补传。"
                )
            )
        if on_wait is not None:
            on_wait(attempt)
        logger.info("[subtitle] 稿件仍在转码，%.0fs 后重试（第 %d 次）。",
                    poll_interval_seconds, attempt)
        if cancel_event is None:
            time.sleep(poll_interval_seconds)
        elif cancel_event.wait(poll_interval_seconds):
            # ``wait`` returns True only when the flag went up, so this is the
            # cancellation check point the sleep used to swallow for 20 s.
            raise CancelledError()


# --------------------------------------------------------------------------- #
# upload
# --------------------------------------------------------------------------- #
def upload_subtitle(
    client: BiliBiliClient,
    *,
    cid: int,
    lan: str,
    bcc: Mapping[str, Any],
    aid: int | None = None,
    bvid: str = "",
    submit: bool = True,
    allow_unknown_lan: bool = False,
) -> dict[str, Any]:
    """POST one bcc document against one page (``cid``) of one archive.

    ``submit=False`` stores it as a draft in the creator center instead of
    finalising it.  Note that even ``submit=True`` does not necessarily make the
    subtitle visible -- see the module docstring.
    """
    if not client.is_logged_in or not client.csrf:
        raise UploadFailedError(detail="上传字幕前必须先登录（缺少 bili_jct）。")
    if not cid:
        raise MetaInvalidError(detail="上传字幕需要分P的 cid，不能为 0。")
    if aid is None and not bvid:
        raise MetaInvalidError(detail="上传字幕需要 aid 或 bvid。")
    if not allow_unknown_lan and lan not in KNOWN_LANGUAGES:
        suggestion = REJECTED_LANGUAGE_HINTS.get(lan)
        if suggestion:
            raise MetaInvalidError(
                detail=(
                    f"字幕语言代码 {lan!r} 会被B站拒绝（79011 不合法的语言）。"
                    f"该接口只认裸 ISO 639-1 代码，请改用 {suggestion!r}。"
                )
            )
        raise MetaInvalidError(
            detail=(
                f"未知的字幕语言代码 {lan!r}。该接口只认裸 ISO 639-1 代码"
                f"（已验证：{', '.join(sorted(VERIFIED_LANGUAGES))}），"
                "BCP-47 形式（zh-CN / en-US）一律返回 79011。"
                "确认无误可传 allow_unknown_lan=True。"
            )
        )

    encoded = json.dumps(bcc, ensure_ascii=False, separators=(",", ":"))
    size = len(encoded.encode("utf-8"))
    if size > MAX_BCC_BYTES:
        raise MetaInvalidError(
            detail=f"bcc 体积 {size} 字节，超过本地上限 {MAX_BCC_BYTES} 字节。"
        )

    form: dict[str, Any] = {
        "oid": cid,          # NB: cid, not aid.
        "lan": lan,
        "data": encoded,
        "type": 1,
        "sign": "false",
        "submit": "true" if submit else "false",
        "csrf": client.csrf,
    }
    if aid is not None:
        form["aid"] = aid
    if bvid:
        form["bvid"] = bvid

    body_count = len(bcc.get("body", ())) if isinstance(bcc, Mapping) else 0
    logger.info(
        "[subtitle] 提交字幕：cid=%s, lan=%s, 行数=%d, 体积=%d 字节, submit=%s",
        cid, lan, body_count, size, submit,
    )
    response = client.request_json(
        "post",
        SUBTITLE_DRAFT_SAVE_URL,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=_WRITE_TIMEOUT,
    )
    _check_code(response, "upload subtitle")
    data = response.get("data")
    return dict(data) if isinstance(data, Mapping) else {}


def upload_srt_file(
    client: BiliBiliClient,
    *,
    path: str,
    cid: int,
    lan: str,
    aid: int | None = None,
    bvid: str = "",
    submit: bool = True,
    allow_unknown_lan: bool = False,
    style: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read an .srt from disk and upload it.  The one call the GUI needs."""
    bcc = srt_to_bcc(load_srt_file(path), style=style)
    return upload_subtitle(
        client,
        cid=cid,
        lan=lan,
        bcc=bcc,
        aid=aid,
        bvid=bvid,
        submit=submit,
        allow_unknown_lan=allow_unknown_lan,
    )


# --------------------------------------------------------------------------- #
# helpers (mirrors of seasons.py's, kept local so the modules stay independent)
# --------------------------------------------------------------------------- #
def _safe_response_status(response: Any) -> dict[str, Any]:
    """Allow-list projection of a response for logging.

    Same pattern (and same reasoning) as ``client._safe_response_status``: a
    subtitle rejection body can echo the submitted text back, so only the code is
    ever logged.
    """
    if not isinstance(response, Mapping):
        return {"type": type(response).__name__}
    return {key: response[key] for key in ("code", "message") if key in response}


def _check_code(response: Mapping[str, Any], action: str) -> None:
    if not isinstance(response, Mapping):
        raise UploadFailedError(detail=f"{action}: {_MALFORMED_DETAIL}")
    code = _as_int(response.get("code"))
    if code is None:
        raise UploadFailedError(detail=f"{action}: {_MALFORMED_DETAIL}, no code field")
    if code == 0:
        return
    message = response.get("message", response.get("msg", ""))
    if not isinstance(message, str):
        message = ""
    logger.warning(
        "%s rejected: %s", action, redact_text(repr(_safe_response_status(response)))
    )
    raise classify_bili_response(code, message, CONTEXT_ARCHIVE)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None
