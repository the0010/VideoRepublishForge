"""Season (合集) management for the bilibili member center.

Ported from biliup ``biliup/plugins/bili_webup.py:796-968`` (MIT, Copyright (c)
2019 ForgQi).  Upstream: https://github.com/biliup/biliup
License text: THIRD_PARTY_LICENSES/biliup-MIT.txt

This is the block ``client.py`` lists as deferred ("the SEASON management block
(:796-967)").  Upstream implements it as six methods on its ``BiliBili`` class;
here they are module-level functions taking an authenticated
:class:`~media_sink.bili.client.BiliBiliClient` as their first argument, so the
client keeps its one-to-one correspondence with upstream's file and stays
diffable against it.  Only the client's three public extension points are used
(:attr:`~media_sink.bili.client.BiliBiliClient.csrf`,
:meth:`~media_sink.bili.client.BiliBiliClient.request_json` and
``register_secret``); no private member is touched.

Local changes
-------------
1. **DTOs.**  Upstream returns the raw ``data`` dict of every read endpoint and
   leaves the caller to walk ``data['seasons'][0]['sections']['sections'][0]['id']``
   by hand (documented at :816).  The three read shapes are parsed into the frozen
   dataclasses :class:`Season`, :class:`SeasonSection` and :class:`SeasonEpisode`
   instead.  ``get_video_info`` keeps returning a raw dict on purpose -- it is the
   full ``/x/web-interface/view`` archive view, of which only ``title`` and
   ``pages[0].cid`` are used, and pinning the rest into a DTO would freeze a shape
   this module never verified.
2. **Bare ``RuntimeError`` -> classified errors.**  All six upstream methods raise
   ``RuntimeError(f"... failed: {...}")`` (:820, :846, :861, :898, :921, :966).
   Every non-zero ``code`` here goes through
   :func:`media_sink.errors.classify_bili_response` with
   :data:`~media_sink.errors.CONTEXT_SEASON`, so callers always receive a
   :class:`~media_sink.errors.BiliUploadError` subclass carrying a stable code and
   recovery actions.  A malformed (non-dict / codeless) response becomes
   ``UploadFailedError`` rather than a ``KeyError``.
3. **Not-logged-in pre-check.**  Upstream interpolates ``self.__bili_jct`` into the
   request unconditionally, so an unauthenticated caller sends ``csrf=None`` (or
   ``csrf=``) to bilibili and gets an opaque ``-101``.  The three write operations
   here raise :class:`~media_sink.errors.NotLoggedInError` *before* any request
   leaves the process.
4. **Pagination.**  Upstream's ``list_seasons`` (:796) is a single page and it
   never exposes a way to walk the rest.  :func:`list_all_seasons` walks them,
   bounded by :data:`MAX_SEASON_PAGES` so a server that ignores ``pn`` cannot spin
   the loop forever.
5. **Logging.**  Upstream logs nothing here.  Response logging follows
   ``client.py``'s ``_safe_response_status`` allow-list pattern (never the whole
   body) and every free-text fragment goes through ``core.redaction.redact_text``.

Fidelity note: the request shapes below (form vs. json, and where ``csrf`` goes)
differ per endpoint in ways that are not guessable from the endpoint names.  They
are reproduced exactly as upstream sends them; each is marked with its upstream
line.  None of them has been independently verified against a live account by
this port.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.redaction import redact_text

from ..errors import (
    CONTEXT_SEASON,
    BiliUploadError,
    NotLoggedInError,
    UploadFailedError,
    classify_bili_response,
)
from .client import BiliBiliClient

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Endpoints.  As in ``client.py``: bilibili's member-center APIs are undocumented
# and change without notice, so every URL this module talks to is collected here.
# --------------------------------------------------------------------------- #
#: upstream :810
SEASONS_LIST_URL = "https://member.bilibili.com/x2/creative/web/seasons"
#: upstream :843
SEASON_SECTION_URL = "https://member.bilibili.com/x2/creative/web/season/section"
#: upstream :858 -- the only public (non member-center) endpoint of the family.
VIDEO_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
#: upstream :890
SEASON_EPISODES_ADD_URL = (
    "https://member.bilibili.com/x2/creative/web/season/section/episodes/add"
)
#: upstream :916
SEASON_EPISODE_DEL_URL = (
    "https://member.bilibili.com/x2/creative/web/season/section/episode/del"
)
#: upstream :955
SEASON_SECTION_EDIT_URL = (
    "https://member.bilibili.com/x2/creative/web/season/section/edit"
)

#: Upstream :812 hard-codes these three alongside ``pn``/``ps``; they are not
#: parameters of ``list_seasons`` there and are not exposed here either.
_SEASONS_FIXED_PARAMS = {"order": "mtime", "sort": "desc", "draft": 1}

#: Upstream default page size, :796 (``ps=30``).
DEFAULT_PAGE_SIZE = 30

#: Hard ceiling on the pages :func:`list_all_seasons` will request.
#:
#: The loop already stops on a short/empty page and on the ``page.total`` count,
#: but neither is trustworthy: this is an undocumented endpoint, and a server that
#: ignores ``pn`` (or keeps reporting a total it never reaches) would otherwise
#: spin forever inside a GUI worker.  100 pages x the 30-item default is 3000
#: seasons -- orders of magnitude past any real creator account, so the cap can
#: only ever fire on a misbehaving server, never on a legitimate library.
MAX_SEASON_PAGES = 100

#: Upstream ``sort_season_episodes`` sends these two constants inside ``section``
#: and never varies them (:958-961); ``type=1`` is the "正片" section type.
_SECTION_TYPE_REGULAR = 1
#: Upstream default section title, :925.
DEFAULT_SECTION_TITLE = "正片"

#: Upstream timeouts: 10s for every call except ``sort_season_episodes`` (:963).
_READ_TIMEOUT = 10
_WRITE_TIMEOUT = 10
_SORT_TIMEOUT = 15

#: Upstream sets this header explicitly on both json posts (:882, :962).
_JSON_HEADERS = {"Content-Type": "application/json; charset=UTF-8"}

_MALFORMED_DETAIL = "season response is malformed"


# --------------------------------------------------------------------------- #
# DTOs
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class SeasonEpisode:
    """One video inside a season section.

    Fields taken from the response sample upstream documents at :832::

        {'id': 176218279, 'aid': 12345, 'cid': 67890, 'title': '...', ...}

    ``episode_id`` is that ``id``: the season-internal identifier, **not** the
    ``aid``.  It is what :func:`remove_from_season` and :func:`sort_season_episodes`
    address videos by (upstream :906-908, :934).
    """

    episode_id: int
    aid: int
    cid: int
    title: str


@dataclass(frozen=True, slots=True)
class SeasonSection:
    """A section ("小节") of a season, and the episodes it holds.

    ``list_seasons`` returns sections without episodes (upstream :805 shows only
    ``{'id': 8081933, 'title': '正片', ...}`` nested under ``sections.sections``);
    ``get_season_section`` returns the episode list.  ``episodes`` is therefore an
    empty tuple for sections that came from :func:`list_seasons`, and
    ``season_id`` is ``None`` there because that response nests the section under
    its season rather than repeating the id inside it.
    """

    section_id: int
    title: str
    season_id: int | None = None
    episodes: tuple[SeasonEpisode, ...] = ()


@dataclass(frozen=True, slots=True)
class Season:
    """A season ("合集") and its sections.

    Flattened from the two-level shape upstream documents at :802-807::

        {'season': {'id': 7320255, 'title': '我的合集', ...},
         'sections': {'sections': [{'id': 8081933, 'title': '正片', ...}]}}

    so that ``season.sections[0].section_id`` replaces upstream's documented
    ``data['seasons'][0]['sections']['sections'][0]['id']`` (:816).
    """

    season_id: int
    title: str
    sections: tuple[SeasonSection, ...] = ()


# --------------------------------------------------------------------------- #
# Read operations
# --------------------------------------------------------------------------- #
def list_seasons(
    client: BiliBiliClient,
    *,
    pn: int = 1,
    ps: int = DEFAULT_PAGE_SIZE,
) -> tuple[Season, ...]:
    """One page of the account's seasons (upstream :796).

    Request shape, verbatim from upstream :810-814: ``GET`` with the query
    ``{'pn', 'ps', 'order': 'mtime', 'sort': 'desc', 'draft': 1}``.  No ``csrf``
    -- this is a read and upstream sends none, so none is sent here.

    Returns only the parsed page.  The paging counters live in the same response
    and are consumed by :func:`list_all_seasons`; a caller that needs a single
    page rarely needs them, and returning them would make the common case
    (iterating seasons) awkward.
    """
    data, _ = _list_seasons_page(client, pn=pn, ps=ps)
    return data


def list_all_seasons(
    client: BiliBiliClient,
    *,
    ps: int = DEFAULT_PAGE_SIZE,
    max_pages: int = MAX_SEASON_PAGES,
) -> tuple[Season, ...]:
    """Every season of the account, walking upstream's paged endpoint (:796).

    Not in upstream: ``list_seasons`` there returns one page and stops.  The walk
    ends at the first of four conditions -- an empty page, a page shorter than
    ``ps``, the ``page.total`` count being reached, or ``max_pages``.  The last
    one exists because the other three all rely on the server behaving; see
    :data:`MAX_SEASON_PAGES`.
    """
    if ps < 1:
        raise UploadFailedError(detail=f"invalid page size: {ps}")
    limit = max(1, min(int(max_pages), MAX_SEASON_PAGES))

    collected: list[Season] = []
    total: int | None = None
    for pn in range(1, limit + 1):
        page, page_info = _list_seasons_page(client, pn=pn, ps=ps)
        collected.extend(page)
        if total is None:
            total = _as_int(page_info.get("total"))
        if not page or len(page) < ps:
            break
        if total is not None and len(collected) >= total:
            break
    else:
        logger.warning(
            "season listing stopped at the %s-page cap; the account may have more",
            limit,
        )
    return tuple(collected)


def _list_seasons_page(
    client: BiliBiliClient,
    *,
    pn: int,
    ps: int,
) -> tuple[tuple[Season, ...], Mapping[str, Any]]:
    """Fetch and parse one page, returning the seasons and the raw ``page`` block."""
    response = client.request_json(
        "get",
        SEASONS_LIST_URL,
        params={"pn": pn, "ps": ps, **_SEASONS_FIXED_PARAMS},
        timeout=_READ_TIMEOUT,
    )
    data = _unwrap(response, "list seasons")
    raw_seasons = data.get("seasons")
    if raw_seasons is None:
        raw_seasons = []
    if not isinstance(raw_seasons, Sequence) or isinstance(raw_seasons, (str, bytes)):
        raise UploadFailedError(detail=f"{_MALFORMED_DETAIL}: seasons is not a list")
    seasons = tuple(
        season
        for entry in raw_seasons
        if (season := _parse_season(entry)) is not None
    )
    page_info = data.get("page")
    return seasons, page_info if isinstance(page_info, Mapping) else {}


def get_season_section(
    client: BiliBiliClient,
    section_id: int,
    *,
    sort: str = "",
) -> SeasonSection:
    """The episodes of one season section (upstream :826).

    Request shape, verbatim from upstream :838-844: ``GET`` with ``{'id':
    section_id}``, and ``sort`` added **only when non-empty** -- upstream builds
    the params dict conditionally (:838-840) rather than sending ``sort=''``.  No
    ``csrf``: read endpoint.

    ``sort`` accepts ``'desc'`` per upstream :835; other values are passed through
    untouched (upstream does not validate it either).
    """
    params: dict[str, Any] = {"id": section_id}
    if sort:
        params["sort"] = sort
    response = client.request_json(
        "get", SEASON_SECTION_URL, params=params, timeout=_READ_TIMEOUT
    )
    data = _unwrap(response, "get season section")
    return _parse_section_payload(data, fallback_section_id=section_id)


def get_video_info(client: BiliBiliClient, aid: int) -> dict[str, Any]:
    """The public archive view of one video (upstream :851).

    Request shape, verbatim from upstream :858-860: ``GET`` with ``{'aid': aid}``
    against ``api.bilibili.com`` -- the only endpoint of this family that is not
    on ``member.bilibili.com``.  No ``csrf``.

    Returned raw, as upstream does (:864): the caller needs ``title`` and
    ``pages[0]['cid']`` to build an :func:`add_to_season` episode (upstream
    :872-878), and the remaining fields of the view response were never verified
    by this port, so freezing them into a DTO would be guesswork.
    """
    response = client.request_json(
        "get", VIDEO_VIEW_URL, params={"aid": aid}, timeout=_READ_TIMEOUT
    )
    return _unwrap(response, "get video info")


# --------------------------------------------------------------------------- #
# Write operations -- all three require a csrf token.
# --------------------------------------------------------------------------- #
def add_to_season(
    client: BiliBiliClient,
    section_id: int,
    episodes: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Add one or more videos to a season section (upstream :866).

    Request shape, verbatim from upstream :880-886 -- note the **doubled csrf**:
    it travels in the query string *and* inside the JSON body.  Upstream
    interpolates it into the URL (``...episodes/add?csrf={self.__bili_jct}``);
    sent as ``params`` here, which is the same bytes on the wire and matches
    ``client.submit_web``'s convention.  Body is JSON (``{'sectionId',
    'episodes', 'csrf'}``) with an explicit ``Content-Type`` header.  Why both
    places carry the token is unknown -- reproduced as-is per upstream :880-886,
    not independently verified.

    Each episode mapping needs ``aid``, ``cid``, ``title`` and ``charging_pay``
    (upstream :872-877, :883).  The contents are passed through unvalidated,
    exactly as upstream does; ``cid`` comes from :func:`get_video_info`.
    """
    csrf = _require_csrf(client)
    if not episodes:
        raise UploadFailedError(detail="no episodes to add")
    response = client.request_json(
        "post",
        SEASON_EPISODES_ADD_URL,
        params={"csrf": csrf},
        json={
            "sectionId": section_id,
            "episodes": [dict(episode) for episode in episodes],
            "csrf": csrf,
        },
        headers=dict(_JSON_HEADERS),
        timeout=_WRITE_TIMEOUT,
    )
    _check_code(response, "add to season")
    return response


def remove_from_season(client: BiliBiliClient, episode_id: int) -> dict[str, Any]:
    """Remove one video from a season (upstream :902).

    Request shape, verbatim from upstream :916-919: ``POST`` with a
    **form-encoded** body (``data=``, not ``json=``) carrying ``{'id', 'csrf'}``,
    and **no csrf in the query string** -- the opposite arrangement from
    :func:`add_to_season` two endpoints over.  Reproduced as-is; not independently
    verified.

    ``episode_id`` is the season-internal id from :func:`get_season_section`, not
    an ``aid`` (upstream :906-908).  One video per call; upstream notes batch
    removal means looping (:910).
    """
    csrf = _require_csrf(client)
    response = client.request_json(
        "post",
        SEASON_EPISODE_DEL_URL,
        data={"id": episode_id, "csrf": csrf},
        timeout=_WRITE_TIMEOUT,
    )
    _check_code(response, "remove from season")
    return response


def sort_season_episodes(
    client: BiliBiliClient,
    section_id: int,
    season_id: int,
    sorts: Sequence[Mapping[str, Any]],
    section_title: str = DEFAULT_SECTION_TITLE,
) -> dict[str, Any]:
    """Reorder the videos of a season section (upstream :925).

    Request shape, verbatim from upstream :955-964: ``POST`` to the *section edit*
    endpoint with ``csrf`` in the **query string only** (it is absent from the
    body, unlike :func:`add_to_season`), a JSON body of::

        {'section': {'id', 'type': 1, 'seasonId', 'title'},
         'sorts': sorts,
         'captcha_token': ''}

    and a 15s timeout instead of the family's usual 10s.  ``type: 1`` and the
    empty ``captcha_token`` are upstream constants (:959, :962) whose meaning this
    port did not verify.

    Upstream's two documented constraints (:938-940) are reproduced verbatim and
    are **not** enforced here, because neither can be checked without a second
    round-trip: ``sorts`` must list *every* episode of the section (a partial list
    is rejected), and ``section_id`` / ``season_id`` / ``section_title`` are all
    mandatory -- omitting any yields ``-400``, which
    :func:`~media_sink.errors.classify_bili_response` maps to ``MetaInvalidError``.
    Each entry of ``sorts`` is ``{'id': episode_id, 'sort': n}`` with ``n``
    starting at 1 (upstream :934, :941).
    """
    csrf = _require_csrf(client)
    if not sorts:
        raise UploadFailedError(detail="no sort entries supplied")
    response = client.request_json(
        "post",
        SEASON_SECTION_EDIT_URL,
        params={"csrf": csrf},
        json={
            "section": {
                "id": section_id,
                "type": _SECTION_TYPE_REGULAR,
                "seasonId": season_id,
                "title": section_title,
            },
            "sorts": [dict(entry) for entry in sorts],
            "captcha_token": "",
        },
        headers=dict(_JSON_HEADERS),
        timeout=_SORT_TIMEOUT,
    )
    _check_code(response, "sort season episodes")
    return response


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _require_csrf(client: BiliBiliClient) -> str:
    """Fail before the request when there is no csrf token to send.

    Local addition (see local change 3 in the module docstring): upstream would
    happily post ``csrf=None``.
    """
    csrf = client.csrf
    if not csrf:
        raise NotLoggedInError(detail="season management requires a bili_jct token")
    return csrf


def _safe_response_status(response: Any) -> dict[str, Any]:
    """Allow-list the loggable fields of a response.

    Same pattern (and same reasoning) as ``client._safe_response_status``: select
    the known-safe keys instead of redacting an entire body after the fact, so an
    unknown new field can never leak because it was never selected.
    """
    if not isinstance(response, Mapping):
        return {"type": type(response).__name__}
    return {key: response[key] for key in ("code", "message", "ttl") if key in response}


def _check_code(response: Mapping[str, Any], action: str) -> None:
    """Raise a classified error unless ``code == 0``.

    Replaces the bare ``RuntimeError`` upstream raises at :820, :846, :861, :898,
    :921 and :966 (local change 2).
    """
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
        "%s rejected: %s",
        action,
        redact_text(repr(_safe_response_status(response))),
    )
    # ``CONTEXT_SEASON``: nothing is being submitted here, and every call
    # addresses a season / section / episode by id, so a stale id becomes
    # ``ResourceNotFoundError`` and the catch-all says "合集操作失败" rather than
    # "投稿失败" (see ``errors.classify_bili_response``).
    error: BiliUploadError = classify_bili_response(code, message, CONTEXT_SEASON)
    raise error


def _unwrap(response: Mapping[str, Any], action: str) -> dict[str, Any]:
    """Check the code and return the ``data`` object as a dict."""
    _check_code(response, action)
    data = response.get("data")
    if not isinstance(data, Mapping):
        raise UploadFailedError(detail=f"{action}: {_MALFORMED_DETAIL}, data is not an object")
    return dict(data)


def _as_int(value: Any) -> int | None:
    """Best-effort int coercion; bilibili sends some ids as strings."""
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


def _as_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _parse_season(entry: Any) -> Season | None:
    """Flatten one ``seasons[]`` element (upstream shape at :802-806).

    Returns ``None`` for an entry with no usable season id rather than raising:
    one malformed row in a listing must not make the whole season picker
    unusable.
    """
    if not isinstance(entry, Mapping):
        return None
    season_block = entry.get("season")
    if not isinstance(season_block, Mapping):
        # Tolerate a future flattened shape rather than dropping the row.
        season_block = entry
    season_id = _as_int(season_block.get("id"))
    if season_id is None:
        return None

    raw_sections: Any = ()
    sections_block = entry.get("sections")
    if isinstance(sections_block, Mapping):
        raw_sections = sections_block.get("sections") or ()
    elif isinstance(sections_block, Sequence) and not isinstance(sections_block, (str, bytes)):
        raw_sections = sections_block
    if not isinstance(raw_sections, Sequence) or isinstance(raw_sections, (str, bytes)):
        raw_sections = ()

    sections = tuple(
        section
        for raw in raw_sections
        if (section := _parse_section(raw, default_season_id=season_id)) is not None
    )
    return Season(
        season_id=season_id,
        title=_as_str(season_block.get("title")),
        sections=sections,
    )


def _parse_section(raw: Any, *, default_season_id: int | None = None) -> SeasonSection | None:
    """Parse a bare section object (no episodes)."""
    if not isinstance(raw, Mapping):
        return None
    section_id = _as_int(raw.get("id"))
    if section_id is None:
        return None
    season_id = _as_int(raw.get("seasonId"))
    if season_id is None:
        season_id = _as_int(raw.get("season_id"))
    if season_id is None:
        season_id = default_season_id
    return SeasonSection(
        section_id=section_id,
        title=_as_str(raw.get("title")),
        season_id=season_id,
    )


def _parse_section_payload(data: Mapping[str, Any], *, fallback_section_id: int) -> SeasonSection:
    """Parse a ``season/section`` response body into a populated section.

    Upstream only ever reads ``data['episodes']`` from this response (its own
    example at :946 does ``section['episodes']``) and never documents where the
    section's own metadata sits, so both layouts are accepted: a nested
    ``data['section']`` object if present, otherwise the top level.  Marked
    "依据上游 :826，未独立验证".
    """
    section_block = data.get("section")
    if not isinstance(section_block, Mapping):
        section_block = data
    section_id = _as_int(section_block.get("id"))
    if section_id is None:
        section_id = fallback_section_id
    season_id = _as_int(section_block.get("seasonId"))
    if season_id is None:
        season_id = _as_int(section_block.get("season_id"))

    raw_episodes = data.get("episodes")
    if raw_episodes is None and isinstance(section_block, Mapping):
        raw_episodes = section_block.get("episodes")
    if not isinstance(raw_episodes, Sequence) or isinstance(raw_episodes, (str, bytes)):
        raw_episodes = ()
    episodes = tuple(
        episode
        for raw in raw_episodes
        if (episode := _parse_episode(raw)) is not None
    )
    return SeasonSection(
        section_id=section_id,
        title=_as_str(section_block.get("title")),
        season_id=season_id,
        episodes=episodes,
    )


def _parse_episode(raw: Any) -> SeasonEpisode | None:
    """Parse one episode (upstream documents the shape at :832)."""
    if not isinstance(raw, Mapping):
        return None
    episode_id = _as_int(raw.get("id"))
    if episode_id is None:
        return None
    return SeasonEpisode(
        episode_id=episode_id,
        aid=_as_int(raw.get("aid")) or 0,
        cid=_as_int(raw.get("cid")) or 0,
        title=_as_str(raw.get("title")),
    )


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_SECTION_TITLE",
    "MAX_SEASON_PAGES",
    "SEASONS_LIST_URL",
    "SEASON_EPISODES_ADD_URL",
    "SEASON_EPISODE_DEL_URL",
    "SEASON_SECTION_EDIT_URL",
    "SEASON_SECTION_URL",
    "VIDEO_VIEW_URL",
    "Season",
    "SeasonEpisode",
    "SeasonSection",
    "add_to_season",
    "get_season_section",
    "get_video_info",
    "list_all_seasons",
    "list_seasons",
    "remove_from_season",
    "sort_season_episodes",
]
