"""Archive listing and archive editing for the cookie-authenticated member center.

Ported from biliup (MIT, Copyright (c) 2019 ForgQi).
Upstream: https://github.com/biliup/biliup
License text: THIRD_PARTY_LICENSES/biliup-MIT.txt

Upstream provenance, endpoint by endpoint
-----------------------------------------

``x/web/archives`` (listing)
    ``crates/biliup/src/uploader/bilibili.rs:878`` ``BiliBili::archives`` -- GET with
    the two query parameters ``status`` and ``pn``, authenticated by **cookie only**
    (:882-885 build a cookie jar; no ``access_key`` is involved).  The response
    shape is pinned by the strongly typed ``Archive`` struct (:158-172), the
    ``RawArchivePage`` / ``RawArchiveAudit`` / ``RawArchivePageMetadata`` structs
    (:183-200) and the round-trip test at :1059-1070.
    The pagination walk is ``recent_archives_page`` (:911) plus the pure
    ``pagination_plan`` (:209) and ``validate_archive_page_metadata`` (:298); both
    are re-implemented here as :func:`_pagination_plan` and
    :func:`_validate_page_metadata`.
    The accepted ``status`` strings are enumerated by the server-side validator
    ``ArchivesQuery::validate`` in
    ``crates/biliup-cli/src/server/api/bilibili_endpoints.rs:91-105``.

``x/vu/web/edit`` (editing)
    ``crates/biliup/src/uploader/bilibili.rs:582`` ``BiliBili::edit_by_web`` -- POST
    with the archive payload as the JSON body and ``t`` (milliseconds) plus ``csrf``
    in the query string.  The Python side of upstream posts the very same body to
    the very same endpoint with only ``?csrf=`` and no ``t``
    (``biliup/plugins/bili_webup_sync.py:724`` ``submit_web(post_data, edit=True)``),
    which is what makes it safe to reuse
    :func:`media_sink.bili.client.build_submit_payload` unchanged: upstream's edit
    body **is** its submit body, the ``Studio`` struct (:30-147).

    Identifier field: ``Studio`` carries exactly one archive identifier, ``aid:
    Option<u64>`` at ``bilibili.rs:122-124``, documented there as
    "aid 要追加视频的 avid".  There is no ``bvid`` field anywhere in ``Studio``, so
    the edit body must carry ``aid`` and must **not** carry ``bvid``.

Local changes
-------------
* Async ``reqwest`` becomes a synchronous call through
  ``BiliBiliClient.request_json``, so transport failures arrive as
  ``media_sink.errors`` instances instead of raw exceptions.  Only the three public
  extension points of the client (:attr:`~.client.BiliBiliClient.csrf`,
  ``request_json``, ``register_secret``) are used.
* Upstream builds a throw-away ``reqwest`` client with its own cookie jar for every
  listing call (:882-889); here the already authenticated session is reused.
* Upstream returns ``serde_json::Value`` blobs (``archives`` :878) or a typed struct
  with no escape hatch (``Archive`` :158).  :class:`ArchiveSummary` does both: the
  thirteen fields upstream declares are parsed, and the untouched entry is kept in
  :attr:`ArchiveSummary.raw` so a field this port has no evidence for is still
  reachable without inventing a name for it.
* ``pn``/``max_pages`` bounds are validated before any request goes out, matching
  upstream ``recent_archives_page`` :918-923.
* Errors are classified through ``media_sink.errors.classify_bili_response``
  instead of upstream's ``Kind::Custom(format!(...))`` string wrapping, and every
  log line goes through ``core.redaction.redact_text`` with the response-body
  allow-list pattern of ``client.py:202``.

Known capability gap: appending a part to a published archive
-------------------------------------------------------------
Upstream's "append" flow is ``crates/biliup-cli/src/uploader.rs:208`` ``append``:
upload the new file, call ``studio_data`` (:679) to fetch the archive's **current**
``videos`` list, append to it, then ``edit_by_web``.  ``studio_data`` is built on
``video_data`` (``bilibili.rs:657``), whose only endpoint is
``https://member.bilibili.com/x/client/archive/view?access_key=...`` -- an
``access_key`` (app-token) endpoint.

LinguaForge is cookie-only by construction: the password/app-token login and
``submit_client`` were removed in phase 1 (see ``client.py``'s "Local changes"),
so no ``access_key`` exists and that endpoint is unreachable.  A full sweep of the
upstream tree found **no** cookie-authenticated archive-detail endpoint -- the
complete inventory of ``member.bilibili.com`` URLs upstream knows about contains
exactly one archive-detail URL, the ``access_key`` one above.

Because an edit submits the *whole* archive body, sending an edit without the
existing ``videos`` list would not append a part -- it would **replace** the
archive's parts with whatever was passed.  Rather than guess an endpoint URL,
:func:`append_video_to_archive` refuses with an explanatory error.  Closing this
gap needs a verified cookie-authenticated detail endpoint (real-browser capture or
further research), not a code change here.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from core.redaction import redact_text

from ..errors import (
    CONTEXT_ARCHIVE,
    ArchiveAppendUnsupportedError,
    MetaInvalidError,
    NotLoggedInError,
    SubmitRejectedError,
    UploadFailedError,
    classify_bili_response,
)
from ..models import ArchiveMeta
from .client import BiliBiliClient, build_submit_payload

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Endpoints.  Same rule as ``client.py``: every URL this module talks to lives
# here, so an endpoint change is a one-line diff and an audit needs one look.
# --------------------------------------------------------------------------- #
#: upstream ``crates/biliup/src/uploader/bilibili.rs:879``
ARCHIVES_URL = "https://member.bilibili.com/x/web/archives"
#: upstream ``crates/biliup/src/uploader/bilibili.rs:588`` and
#: ``biliup/plugins/bili_webup_sync.py:731``
ARCHIVE_EDIT_URL = "https://member.bilibili.com/x/vu/web/edit"


# --------------------------------------------------------------------------- #
# Archive status filter.
#
# The exact strings come from upstream's own server-side validator,
# ``bilibili_endpoints.rs:96-104``, which is the only place upstream enumerates
# what the ``status`` parameter accepts.  Note that "all" is not a magic word the
# API understands -- upstream translates it into the comma-joined triple below.
# --------------------------------------------------------------------------- #
#: ``bilibili_endpoints.rs:100``
STATUS_ALL = "is_pubing,pubed,not_pubed"
#: ``bilibili_endpoints.rs:101`` -- under review / being published.
STATUS_PUBLISHING = "is_pubing"
#: ``bilibili_endpoints.rs:102`` -- published.
STATUS_PUBLISHED = "pubed"
#: ``bilibili_endpoints.rs:103`` -- not published (draft / rejected).
STATUS_NOT_PUBLISHED = "not_pubed"

#: Every value upstream is willing to send.  Anything else is rejected locally
#: rather than sent and guessed at, exactly as ``ArchivesQuery::validate`` does.
ARCHIVE_STATUSES: tuple[str, ...] = (
    STATUS_ALL,
    STATUS_PUBLISHING,
    STATUS_PUBLISHED,
    STATUS_NOT_PUBLISHED,
)

#: Hard ceiling on how many pages one walk may fetch.
#:
#: Rationale: upstream's ``recent_archives_page`` (bilibili.rs:911) accepts an
#: unbounded ``max_pages``, but the only caller that faces a user -- the web API
#: at ``bilibili_endpoints.rs:88`` -- clamps it with ``(1..=20).contains(...)``.
#: 20 pages is therefore the largest fan-out upstream itself considers acceptable
#: against this endpoint, and it is what a "fetch everything" convenience function
#: must not exceed: an account with thousands of archives would otherwise turn one
#: innocuous call into hundreds of sequential requests and look like a scraper.
#: Walks that hit the ceiling are reported through
#: :attr:`ArchivePage.truncated` instead of failing, so the caller can say so in
#: the UI rather than silently showing a partial list.
MAX_ARCHIVE_PAGES = 20

#: Read timeout for the listing endpoint.  Upstream allows 60s (bilibili.rs:886);
#: this is a foreground, user-visible list, so a shorter budget is better -- the
#: user gets an error they can retry instead of a frozen page.
LIST_TIMEOUT_SECONDS = 30
#: Upstream's own submit/edit timeout (``bili_webup_sync.py:733``: ``timeout=5``).
EDIT_TIMEOUT_SECONDS = 15


def _safe_response_status(response: Any) -> dict[str, Any]:
    """Return only fixed, non-credential status fields for logging.

    Same allow-list pattern as ``client.py:202``: naming the loggable keys means a
    field that shows up in a future API revision can never leak, because it was
    never selected in the first place.
    """
    if not isinstance(response, dict):
        return {"type": type(response).__name__}
    return {key: response[key] for key in ("code", "OK") if key in response}


def _log_safe(text: str) -> str:
    """Everything this module puts in a log line goes through here first."""
    return redact_text(text)


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce a JSON number to ``int`` without letting a bad type abort a page.

    bilibili occasionally returns numeric fields as strings.  A single unparsable
    field must not cost the user the whole listing, and the untouched value stays
    reachable through :attr:`ArchiveSummary.raw`.
    """
    if isinstance(value, bool):  # bool is an int subclass; never meant numerically
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _as_str(value: Any) -> str:
    return "" if value is None else str(value)


@dataclass(frozen=True, slots=True)
class ArchiveSummary:
    """One row of the archive-management list.

    Every declared field is taken from upstream's ``Archive`` struct
    (``crates/biliup/src/uploader/bilibili.rs:158-172``), which is a
    ``#[derive(Deserialize)]`` over the raw entry and therefore states the wire
    names exactly.  The same thirteen names are mirrored on upstream's frontend as
    ``interface BiliArchive`` (``app/lib/api-streamer.ts:131-146``), and four of
    them (``bvid``, ``state``/``state_desc``, ``reject_reason``, ``ptime``/``ctime``)
    are additionally exercised by the archive table at
    ``app/(app)/archives/page.tsx:33-61``.

    No field is declared here that upstream does not declare.  Anything else the
    API sends survives untouched in :attr:`raw`.

    ==========================  ================================================
    field                       upstream evidence
    ==========================  ================================================
    ``aid``                     ``Archive.aid`` bilibili.rs:159; the identifier the
                                edit endpoint wants (see module docstring)
    ``bvid``                    ``Archive.bvid`` :160
    ``title``                   ``Archive.title`` :161
    ``cover``                   ``Archive.cover`` :162
    ``reject_reason``           ``Archive.reject_reason`` :163
    ``reject_reason_url``       ``Archive.reject_reason_url`` :164
    ``duration``                ``Archive.duration`` :165 (seconds)
    ``desc``                    ``Archive.desc`` :166
    ``state``                   ``Archive.state`` :167; ``0`` / ``-2`` / ``-30`` are
                                the three values upstream colours specially in
                                ``Archive::to_string_pretty`` :304-309
    ``state_desc``              ``Archive.state_desc`` :168 -- the human-readable
                                form of ``state``; display this, do not translate
                                ``state`` locally
    ``dtime``                   ``Archive.dtime`` :169 (scheduled release, unix)
    ``ptime``                   ``Archive.ptime`` :170 (publish time, unix)
    ``ctime``                   ``Archive.ctime`` :171 (create time, unix)
    ==========================  ================================================
    """

    aid: int
    bvid: str
    title: str
    cover: str = ""
    reject_reason: str = ""
    reject_reason_url: str = ""
    duration: int = 0
    desc: str = ""
    state: int = 0
    state_desc: str = ""
    dtime: int = 0
    ptime: int = 0
    ctime: int = 0
    #: The entry exactly as the API sent it.  Present so an undocumented field is
    #: reachable without this module having to invent a name (and a meaning) for
    #: it.  Treat it as read-only: the dataclass is frozen, this dict is not.
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ArchivePage:
    """Result of one pagination walk, mirroring upstream ``ArchivePage`` (:175-182).

    ``truncated`` has no upstream counterpart: upstream's caller passes an explicit
    ``max_pages`` and is expected to know it clamped the walk, while
    :func:`list_all_archives` applies :data:`MAX_ARCHIVE_PAGES` on the caller's
    behalf.  Without this flag a clamped walk is indistinguishable from a complete
    one, and the UI would present a partial list as the whole account.
    """

    from_page: int
    page_size: int
    total: int
    total_pages: int
    fetched_pages: int
    archives: tuple[ArchiveSummary, ...]
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _PageMetadata:
    """The ``data.page`` object: upstream ``RawArchivePageMetadata`` :183-187."""

    ps: int
    count: int


@dataclass(frozen=True, slots=True)
class _PaginationPlan:
    """Port of upstream ``PaginationPlan`` :202-209."""

    page_size: int
    total: int
    total_pages: int
    fetched_pages: int
    to_page: int
    truncated: bool


# --------------------------------------------------------------------------- #
# Listing
# --------------------------------------------------------------------------- #
def _parse_archive(entry: Any) -> ArchiveSummary:
    """Turn one ``arc_audits[i].Archive`` object into a DTO."""
    if not isinstance(entry, dict):
        raise UploadFailedError(f"unexpected archive entry type: {type(entry).__name__}")
    return ArchiveSummary(
        aid=_as_int(entry.get("aid")),
        bvid=_as_str(entry.get("bvid")),
        title=_as_str(entry.get("title")),
        cover=_as_str(entry.get("cover")),
        reject_reason=_as_str(entry.get("reject_reason")),
        reject_reason_url=_as_str(entry.get("reject_reason_url")),
        duration=_as_int(entry.get("duration")),
        desc=_as_str(entry.get("desc")),
        state=_as_int(entry.get("state")),
        state_desc=_as_str(entry.get("state_desc")),
        dtime=_as_int(entry.get("dtime")),
        ptime=_as_int(entry.get("ptime")),
        ctime=_as_int(entry.get("ctime")),
        raw=dict(entry),
    )


def _parse_archive_page(data: Any) -> tuple[_PageMetadata, tuple[ArchiveSummary, ...]]:
    """Port of upstream ``parse_archive_page`` :269-284.

    Upstream deliberately fails when ``arc_audits`` is missing on a non-empty
    result ("archive API omitted entries for a non-empty result", :276-279) rather
    than reporting an empty list; that distinction is preserved, because silently
    showing "no archives" to a user who has archives is the worse outcome.
    """
    if not isinstance(data, dict):
        raise UploadFailedError(f"unexpected archive payload type: {type(data).__name__}")
    page = data.get("page")
    if not isinstance(page, dict):
        raise UploadFailedError("archive API returned no pagination metadata")
    metadata = _PageMetadata(ps=_as_int(page.get("ps")), count=_as_int(page.get("count")))

    audits = data.get("arc_audits")
    if audits is None:
        if metadata.count == 0:
            return metadata, ()
        raise UploadFailedError("archive API omitted entries for a non-empty result")
    if not isinstance(audits, list):
        raise UploadFailedError(f"unexpected arc_audits type: {type(audits).__name__}")

    archives: list[ArchiveSummary] = []
    for audit in audits:
        if not isinstance(audit, dict) or "Archive" not in audit:
            # Upstream's serde derive rejects the whole page here (:271, exercised
            # by ``malformed_archive_entries_are_reported_instead_of_silently_dropped``
            # :1073-1082).  Dropping the row instead would under-report the list.
            raise UploadFailedError("archive API returned an entry without an Archive object")
        archives.append(_parse_archive(audit["Archive"]))
    return metadata, tuple(archives)


def _pagination_plan(
    page_size: int, total: int, from_page: int, max_pages: int | None
) -> _PaginationPlan:
    """Port of upstream ``pagination_plan`` :209-267 (pure, no I/O)."""
    if from_page < 1:
        raise MetaInvalidError("from_page must be at least 1")
    if max_pages is not None and max_pages < 1:
        raise MetaInvalidError("max_pages must be at least 1")
    if page_size <= 0:
        raise UploadFailedError("archive API returned a zero page size")

    total_pages = math.ceil(total / page_size) if total > 0 else 0

    if total_pages == 0:
        if from_page != 1:
            raise MetaInvalidError("from_page exceeds the empty archive result")
        return _PaginationPlan(
            page_size=page_size,
            total=total,
            total_pages=0,
            fetched_pages=1,
            to_page=1,
            truncated=False,
        )
    if from_page > total_pages:
        raise MetaInvalidError(f"from_page {from_page} exceeds total_pages {total_pages}")

    remaining_pages = total_pages - from_page + 1
    if max_pages is None:
        fetched_pages = remaining_pages
    else:
        fetched_pages = min(remaining_pages, max_pages)
    return _PaginationPlan(
        page_size=page_size,
        total=total,
        total_pages=total_pages,
        fetched_pages=fetched_pages,
        to_page=from_page + fetched_pages - 1,
        truncated=fetched_pages < remaining_pages,
    )


def _validate_page_metadata(expected: _PageMetadata, actual: _PageMetadata) -> None:
    """Port of upstream ``validate_archive_page_metadata`` :298-312.

    A page size or total that moves mid-walk means the underlying result set
    shifted (a new submission landed, one was deleted), so the accumulated pages no
    longer describe a single consistent list.
    """
    if actual.ps <= 0:
        raise UploadFailedError("archive API returned a zero page size")
    if actual != expected:
        raise UploadFailedError("archive API pagination metadata changed between pages")


def _fetch_page(
    client: BiliBiliClient, *, status: str, pn: int, ps: int | None
) -> tuple[_PageMetadata, tuple[ArchiveSummary, ...]]:
    """One GET against :data:`ARCHIVES_URL`, upstream ``archives`` :878-907."""
    params: dict[str, Any] = {"status": status, "pn": pn}
    if ps is not None:
        # Not upstream-verified: upstream only ever sends ``status`` and ``pn``
        # (:880).  ``ps`` is the name the *response* uses for the page size
        # (``RawArchivePageMetadata.ps`` :184), so it is the only defensible guess
        # for the request-side name -- which is why it is opt-in and omitted from
        # the query entirely when the caller leaves it alone.
        params["ps"] = ps

    payload = client.request_json(
        "get", ARCHIVES_URL, params=params, timeout=LIST_TIMEOUT_SECONDS
    )
    code = _as_int(payload.get("code"), default=-1)
    if code != 0:
        logger.error("archive listing rejected: %s", _safe_response_status(payload))
        raise classify_bili_response(
            code, _log_safe(str(payload.get("message", ""))), CONTEXT_ARCHIVE
        )
    metadata, archives = _parse_archive_page(payload.get("data"))
    logger.debug(
        "archive page pn=%s parsed: %s entries, %s",
        pn,
        len(archives),
        _safe_response_status(payload),
    )
    return metadata, archives


def _check_status(status: str) -> str:
    """Reject a status upstream never sends instead of forwarding a guess.

    Mirrors ``ArchivesQuery::validate`` (``bilibili_endpoints.rs:91-105``), which
    is upstream's own allow-list for this parameter.
    """
    if status not in ARCHIVE_STATUSES:
        raise MetaInvalidError(
            f"unsupported archive status {status!r}; expected one of {ARCHIVE_STATUSES}"
        )
    return status


def list_archives(
    client: BiliBiliClient,
    *,
    status: str = STATUS_ALL,
    pn: int = 1,
    ps: int | None = None,
) -> tuple[ArchiveSummary, ...]:
    """Fetch a single page of the account's archives.

    Read-only.  Authenticated by the session cookie alone -- upstream's ``archives``
    (bilibili.rs:878) attaches a cookie jar and no ``access_key`` -- so this works
    on LinguaForge's cookie-only login path.

    ``ps`` is opt-in and **not** upstream-verified; see the comment at its use site.
    Leave it ``None`` to send exactly the query upstream sends.
    """
    _check_status(status)
    if pn < 1:
        raise MetaInvalidError("pn must be at least 1")
    if ps is not None and ps < 1:
        raise MetaInvalidError("ps must be at least 1")
    _, archives = _fetch_page(client, status=status, pn=pn, ps=ps)
    return archives


def fetch_archive_page(
    client: BiliBiliClient,
    *,
    status: str = STATUS_ALL,
    from_page: int = 1,
    max_pages: int | None = MAX_ARCHIVE_PAGES,
    ps: int | None = None,
) -> ArchivePage:
    """Walk a bounded page range and keep the pagination metadata.

    Port of upstream ``recent_archives_page`` (bilibili.rs:911-947).  ``max_pages``
    is clamped to :data:`MAX_ARCHIVE_PAGES`; passing ``None`` still clamps, because
    an unbounded walk over a large account is a request storm rather than a
    feature.  A walk that stopped early sets :attr:`ArchivePage.truncated`.

    Read-only -- no archive is modified by anything in this function.
    """
    _check_status(status)
    if from_page < 1:
        raise MetaInvalidError("from_page must be at least 1")
    if max_pages is not None and max_pages < 1:
        raise MetaInvalidError("max_pages must be at least 1")
    budget = MAX_ARCHIVE_PAGES if max_pages is None else min(max_pages, MAX_ARCHIVE_PAGES)

    metadata, archives = _fetch_page(client, status=status, pn=from_page, ps=ps)
    plan = _pagination_plan(metadata.ps, metadata.count, from_page, budget)

    collected = list(archives)
    page_num = from_page
    while page_num < plan.to_page:
        page_num += 1
        page_metadata, page_archives = _fetch_page(client, status=status, pn=page_num, ps=ps)
        _validate_page_metadata(metadata, page_metadata)
        collected.extend(page_archives)

    if plan.truncated:
        logger.warning(
            "archive walk stopped at the %s-page ceiling; %s of %s pages fetched",
            MAX_ARCHIVE_PAGES,
            plan.fetched_pages,
            plan.total_pages,
        )
    return ArchivePage(
        from_page=from_page,
        page_size=plan.page_size,
        total=plan.total,
        total_pages=plan.total_pages,
        fetched_pages=plan.fetched_pages,
        archives=tuple(collected),
        truncated=plan.truncated,
    )


def list_all_archives(
    client: BiliBiliClient,
    *,
    status: str = STATUS_ALL,
    max_pages: int = MAX_ARCHIVE_PAGES,
) -> tuple[ArchiveSummary, ...]:
    """Convenience wrapper over :func:`fetch_archive_page` starting at page 1.

    Upstream's ``recent_archives`` (bilibili.rs:957-967) is the same one-line
    projection.  Callers that need to know whether the result was cut short by
    :data:`MAX_ARCHIVE_PAGES` must use :func:`fetch_archive_page` and read
    :attr:`ArchivePage.truncated`.
    """
    return fetch_archive_page(
        client, status=status, from_page=1, max_pages=max_pages
    ).archives


# --------------------------------------------------------------------------- #
# Editing -- destructive
# --------------------------------------------------------------------------- #
def _require_login(client: BiliBiliClient) -> str:
    """Fail before the request, not after it.

    Upstream's Python side does exactly this check (``bili_webup_sync.py:726``:
    ``if not self.__bili_jct: raise``) and for a good reason: an edit posted with an
    empty ``csrf`` is still a POST against a live archive, and relying on the server
    to reject it makes the outcome depend on the server's mood.  Local refusal is
    the only version with zero requests in flight.
    """
    csrf = client.csrf
    if not csrf:
        raise NotLoggedInError("archive editing requires a logged-in session (bili_jct)")
    return csrf


def build_edit_payload(
    meta: ArchiveMeta,
    *,
    aid: int,
    videos: Sequence[Mapping[str, Any]],
    cover_url: str,
) -> dict[str, Any]:
    """Build the ``/x/vu/web/edit`` body: the submit body plus ``aid``.

    Upstream posts the identical ``Studio`` value to ``/x/vu/web/add`` and to
    ``/x/vu/web/edit`` (``bili_webup_sync.py:729-733`` picks between the two URLs
    and posts the same ``post_data``; ``edit_by_web`` bilibili.rs:582 takes the same
    ``&Studio`` that ``submit_by_web`` takes).  So the body is built by
    :func:`media_sink.bili.client.build_submit_payload` -- not by a second,
    drifting copy of the field mapping -- and only the identifier is added.

    ``aid`` is the identifier because it is the only one ``Studio`` has
    (``bilibili.rs:122-124``, ``pub aid: Option<u64>``).  ``bvid`` is deliberately
    **not** added: no upstream code path ever puts it in this body, so sending it
    would be an invention.

    ``videos`` must be the archive's **complete** part list, not just the changed
    parts -- see :func:`edit_archive`.
    """
    if aid <= 0:
        raise MetaInvalidError(f"aid must be a positive archive id, got {aid!r}")
    payload = build_submit_payload(meta, videos=[dict(video) for video in videos], cover_url=cover_url)
    payload["aid"] = aid
    return payload


def edit_archive(client: BiliBiliClient, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Overwrite a published archive's metadata.  **Destructive and irreversible.**

    This is not a patch.  The body is the archive's *entire* description -- title,
    description, tags, category, cover, dynamic, scheduled time **and the full
    ``videos`` part list** -- and the member center replaces the live archive with
    it.  Consequences the caller must internalise:

    * Any field absent or stale in ``payload`` is not "left alone"; it is
      overwritten with what was sent.  In particular an edit carrying a short
      ``videos`` list **deletes** the parts it omits.
    * The archive is already published and publicly visible.  There is no undo, no
      draft step, and no server-side previous version to roll back to.
    * bilibili may re-open the archive for review after an edit, taking a live video
      offline for as long as that takes.

    Therefore the **caller is obliged to obtain explicit user confirmation in the
    UI before invoking this function** -- a second, explicit confirmation naming the
    archive being modified, not a generic "save" button. This function performs no
    confirmation of its own and cannot: it has no way to tell an intentional edit
    from a bug in the layer above.

    Fails before sending anything when the session has no ``bili_jct``.

    Upstream: ``edit_by_web`` (bilibili.rs:582-604) and
    ``submit_web(post_data, edit=True)`` (``bili_webup_sync.py:724-733``).
    """
    csrf = _require_login(client)
    aid = _as_int(payload.get("aid"), default=0)
    if aid <= 0:
        # Without a valid aid the endpoint has no target; sending it anyway is a
        # POST whose effect nobody can predict.  Refuse locally instead.
        raise MetaInvalidError("edit payload carries no positive 'aid'; refusing to submit")
    if "videos" not in payload:
        raise MetaInvalidError(
            "edit payload carries no 'videos' list; submitting would drop every part"
        )

    logger.info("editing archive aid=%s (destructive, overwrites the live archive)", aid)
    response = client.request_json(
        "post",
        ARCHIVE_EDIT_URL,
        # upstream bilibili.rs:588 sends ``t`` (ms) alongside ``csrf``; the Python
        # side (bili_webup_sync.py:731) sends only ``csrf``.  Sending both matches
        # the newer of the two implementations and is a superset of the older one.
        params={"t": int(time.time() * 1000), "csrf": csrf},
        json=dict(payload),
        timeout=EDIT_TIMEOUT_SECONDS,
    )
    code = _as_int(response.get("code"), default=-1)
    if code != 0:
        logger.error("archive edit rejected: %s", _safe_response_status(response))
        error = classify_bili_response(
            code, _log_safe(str(response.get("message", ""))), CONTEXT_ARCHIVE
        )
        if isinstance(error, UploadFailedError):
            error = SubmitRejectedError(error.detail)
        raise error
    logger.info("archive edit accepted: %s", _safe_response_status(response))
    return response


# --------------------------------------------------------------------------- #
# Appending a part -- unavailable, see the module docstring
# --------------------------------------------------------------------------- #
#: Why the append flow cannot be implemented on a cookie-only login.  Kept as a
#: constant so the GUI and the tests assert on one string rather than two copies.
APPEND_UNSUPPORTED_DETAIL = (
    "append requires the archive's current videos list; upstream reads it via "
    "studio_data -> video_data (crates/biliup/src/uploader/bilibili.rs:657), whose "
    "only endpoint is member.bilibili.com/x/client/archive/view?access_key=..., an "
    "app-token endpoint. LinguaForge logs in with cookies only and has no "
    "access_key, and no cookie-authenticated archive-detail endpoint exists "
    "anywhere in the upstream tree. Editing with an incomplete videos list would "
    "delete the archive's existing parts, so no partial implementation is offered."
)


def _append_unsupported_error() -> ArchiveAppendUnsupportedError:
    """The refusal raised by :func:`append_video_to_archive`.

    Used to instantiate ``BiliUploadError`` directly, because no code described a
    capability gap.  ``UploadErrorCode.NOT_SUPPORTED`` and
    :class:`~media_sink.errors.ArchiveAppendUnsupportedError` now do, so the
    refusal is a proper subclass again; the user-facing text and the
    ``RETRY``-free recovery actions live on that class.
    """
    return ArchiveAppendUnsupportedError(APPEND_UNSUPPORTED_DETAIL)


def append_video_to_archive(
    client: BiliBiliClient,
    *,
    aid: int,
    video: Mapping[str, Any],
) -> dict[str, Any]:
    """Not available on a cookie-only login.  Always raises.

    The signature is the one this function would have -- ``aid`` plus one part
    descriptor as returned by ``BiliBiliClient.upload_file`` -- so that the day a
    verified cookie-authenticated archive-detail endpoint exists, only the body
    changes and no caller has to be rewritten.

    Raises immediately and issues **no** request, deliberately: the alternative
    would be an edit built on a guessed or empty ``videos`` list, which does not
    append a part but destroys the archive's existing ones.  See the module
    docstring for the full analysis.
    """
    raise _append_unsupported_error()


__all__ = [
    "APPEND_UNSUPPORTED_DETAIL",
    "ARCHIVES_URL",
    "ARCHIVE_EDIT_URL",
    "ARCHIVE_STATUSES",
    "EDIT_TIMEOUT_SECONDS",
    "LIST_TIMEOUT_SECONDS",
    "MAX_ARCHIVE_PAGES",
    "STATUS_ALL",
    "STATUS_NOT_PUBLISHED",
    "STATUS_PUBLISHED",
    "STATUS_PUBLISHING",
    "ArchivePage",
    "ArchiveSummary",
    "append_video_to_archive",
    "build_edit_payload",
    "edit_archive",
    "fetch_archive_page",
    "list_all_archives",
    "list_archives",
]
