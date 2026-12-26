"""In-memory state for the unified video submission workflow.

This module deliberately has no Qt, network, or persistence responsibilities.  UI
controllers own rendering and I/O; they can use :class:`VideoSubmissionSession`
as the single authority for source records, final submission snapshots, and the
identity/revision tokens attached to asynchronous work.
"""

from __future__ import annotations

from media_source.embedded_metadata import _safe_archive_source

import os
import re
from pathlib import Path
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from media_sink.models import ArchiveMeta, SubtitleTrack, UploadSelection
from subforge_app.file_matching import VIDEO_SUFFIXES

if TYPE_CHECKING:
    from media_source.embedded_metadata import VideoMetadata


SOURCE_FIELDS = frozenset(
    {"title", "url", "translated_title", "uploader", "handle", "description"}
)
FINAL_TEXT_FIELDS = frozenset({"title", "description"})
SELECTION_FIELDS = frozenset({"video_path", "line", "threads", "subtitles"})
_LANGUAGE_SUBTITLE_STEM_RE = re.compile(
    r"^(?P<stem>.+)\.(?P<language>[A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*)$"
)


def normalize_url_alias(value: str) -> str:
    """Normalize only URL scheme/host casing; preserve path, query, and fragment."""
    raw = value.strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, parts.fragment)
    )


def normalize_path_alias(value: str) -> str:
    """Return a lexical absolute path key without touching the filesystem."""
    raw = value.strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.abspath(os.path.normpath(raw)))


@dataclass(slots=True)
class SourceEdits:
    """Editable source fields, kept separately from the latest parsed metadata."""

    title: str = ""
    url: str = ""
    translated_title: str = ""
    uploader: str = ""
    handle: str = ""
    description: str = ""
    manually_edited_fields: set[str] = field(default_factory=set)

    def get(self, name: str) -> str:
        if name not in SOURCE_FIELDS:
            raise KeyError(f"Unknown source field: {name}")
        return getattr(self, name)


@dataclass(slots=True)
class FollowState:
    """Per-field automatic-follow/manual-protection state."""

    following: bool = True
    manual: bool = False
    latest_derived: str = ""

    def set_manual(self) -> bool:
        changed = self.following or not self.manual
        self.following = False
        self.manual = True
        return changed

    def set_following(self) -> bool:
        changed = not self.following or self.manual
        self.following = True
        self.manual = False
        return changed


@dataclass(frozen=True, slots=True)
class RecommendationCandidate:
    """One stored recommendation result or user-adjusted candidate."""

    kind: str
    value: object
    status: str = "ready"
    source: str = ""
    input_signature: str = ""
    revision: int = 0


@dataclass(slots=True)
class SubmissionRecord:
    """One in-memory source/draft/task record with a stable session identity."""

    record_id: str
    generation: int
    metadata: VideoMetadata | None
    source: SourceEdits
    archive_meta: ArchiveMeta
    upload_selection: UploadSelection
    # Opaque UI-independent form state saved/restored by the unified page when
    # switching records. Keep this Qt-free model independent of GUI imports.
    form_snapshot: object | None = None
    recommendation_context: object | None = None
    draft_id: str | None = None
    task_id: str | None = None
    title_state: FollowState = field(default_factory=FollowState)
    description_state: FollowState = field(default_factory=FollowState)
    # The reprint source is initialized from media metadata or the reusable
    # default, then left alone after a user edit (including an intentional
    # clear). It is separate from title/description template follow state.
    archive_source_manually_edited: bool = False
    recommendation_candidates: dict[str, RecommendationCandidate] = field(
        default_factory=dict
    )
    source_language: str = ""
    target_language: str = ""
    translated_title_language: str = ""
    search_root: str = ""
    media_scan_pending: bool = False
    media_scan_generation: int = 0
    subtitle_scan_generation: int = 0
    # Drafts and failed upload tasks have independent identities even when
    # their immutable snapshots point at the same local video as a source
    # record. Only source/manual records participate in metadata path matching.
    path_alias_indexed: bool = True
    request_revision: int = 0
    content_revision: int = 0
    recommendation_revision: int = 0
    manually_edited_selection_fields: set[str] = field(default_factory=set)
    url_aliases: set[str] = field(default_factory=set)
    path_aliases: set[str] = field(default_factory=set)

    @property
    def meta(self) -> ArchiveMeta:
        """Compatibility-friendly short name for the final immutable metadata."""
        return self.archive_meta

    @property
    def selection(self) -> UploadSelection:
        """Compatibility-friendly short name for the final immutable selection."""
        return self.upload_selection


@dataclass(frozen=True, slots=True)
class RequestToken:
    record_id: str
    generation: int
    request_revision: int
    content_revision: int


@dataclass(frozen=True, slots=True)
class MediaScanToken:
    record_id: str
    generation: int
    media_scan_generation: int
    channel: str = "media"


@dataclass(frozen=True, slots=True)
class SubmissionSnapshot:
    record_id: str
    generation: int
    content_revision: int
    meta: ArchiveMeta
    selection: UploadSelection


def _freeze_meta(meta: ArchiveMeta) -> ArchiveMeta:
    """Copy container fields so a snapshot stays immutable at runtime too."""
    return replace(meta, tags=tuple(meta.tags))


def _freeze_selection(selection: UploadSelection) -> UploadSelection:
    tracks = tuple(
        track if isinstance(track, SubtitleTrack) else SubtitleTrack(**track)
        for track in selection.subtitles
    )
    return replace(selection, subtitles=tracks)


class VideoSubmissionSession:
    """Ordered, in-memory collection of unified video submission records."""

    def __init__(self) -> None:
        self._records: OrderedDict[str, SubmissionRecord] = OrderedDict()
        self._url_aliases: dict[str, set[str]] = {}
        self._path_aliases: dict[str, set[str]] = {}
        self._source_subtitle_links: dict[str, set[tuple[str, str]]] = {}
        self._source_subtitle_provenance: dict[str, list[dict[str, object]]] = {}
        self._draft_ids: dict[str, str] = {}
        self._task_ids: dict[str, str] = {}
        self._current_record_id: str | None = None
        self._next_generation = 0

    @property
    def records(self) -> tuple[SubmissionRecord, ...]:
        return tuple(self._records.values())

    @property
    def current_record_id(self) -> str | None:
        return self._current_record_id

    @property
    def current(self) -> SubmissionRecord | None:
        if self._current_record_id is None:
            return None
        return self._records.get(self._current_record_id)

    def __len__(self) -> int:
        return len(self._records)

    def __iter__(self):
        return iter(self._records.values())

    def get(self, record_id: str) -> SubmissionRecord | None:
        return self._records.get(record_id)

    def find_by_url(self, url: str) -> SubmissionRecord | None:
        alias = normalize_url_alias(url)
        record_ids = self._url_aliases.get(alias, set()) if alias else set()
        if len(record_ids) != 1:
            return None
        return self._records.get(next(iter(record_ids)))

    def find_by_path(self, path: str) -> SubmissionRecord | None:
        alias = normalize_path_alias(path)
        record_ids = self._path_aliases.get(alias, set()) if alias else set()
        if len(record_ids) != 1:
            return None
        return self._records.get(next(iter(record_ids)))

    def register_source_subtitle(
        self,
        subtitle_path: str,
        *,
        media_path: str = "",
        source_url: str = "",
        source: str = "producer",
        submission_record_id: str = "",
    ) -> None:
        """Associate an explicitly produced subtitle path with its video source."""
        subtitle_alias = normalize_path_alias(str(subtitle_path or ""))
        if not subtitle_alias:
            return
        links: set[tuple[str, str]] = set()
        raw_media_path = str(media_path or "")
        if raw_media_path and not normalize_url_alias(raw_media_path):
            media_alias = normalize_path_alias(raw_media_path)
            if media_alias:
                links.add(("path", media_alias))
        source_alias = normalize_url_alias(str(source_url or ""))
        if source_alias:
            links.add(("url", source_alias))
        record_id = str(submission_record_id or "").strip()
        if record_id:
            links.add(("record", record_id))
        if links:
            self._source_subtitle_links.setdefault(subtitle_alias, set()).update(links)
            details = self._source_subtitle_provenance.setdefault(subtitle_alias, [])
            for kind, alias in links:
                detail = {
                    "kind": kind,
                    "alias": alias,
                    "source": str(source or "producer"),
                    "submission_record_id": record_id if kind == "record" else "",
                    "active": True,
                    "override": False,
                }
                if detail not in details:
                    details.append(detail)

    def replace_source_subtitle_link(
        self,
        subtitle_path: str,
        *,
        media_path: str = "",
        source_url: str = "",
        source: str = "auto_discovered",
        submission_record_id: str = "",
        override: bool = False,
    ) -> bool:
        """Replace the effective subtitle edge while retaining its provenance.

        Passive discovery cannot replace a producer/user edge. A user selection
        may override the effective edge, while the earlier edge remains in the
        provenance history for recovery and conflict review.
        """
        subtitle_alias = normalize_path_alias(str(subtitle_path or ""))
        if not subtitle_alias:
            return False
        source_name = str(source or "auto_discovered")
        current_details = self._source_subtitle_provenance.setdefault(subtitle_alias, [])
        stronger = any(
            bool(item.get("active"))
            and str(item.get("source", "")) not in {"auto_discovered", "subtitle_auto_link", "automatic"}
            for item in current_details
        )
        if source_name in {"auto_discovered", "subtitle_auto_link", "automatic"} and stronger:
            return False

        links: set[tuple[str, str]] = set()
        raw_media = str(media_path or "")
        if raw_media and not normalize_url_alias(raw_media):
            alias = normalize_path_alias(raw_media)
            if alias:
                links.add(("path", alias))
        url_alias = normalize_url_alias(str(source_url or ""))
        if url_alias:
            links.add(("url", url_alias))
        record_id = str(submission_record_id or "").strip()
        if record_id:
            links.add(("record", record_id))

        old_active = self._source_subtitle_links.get(subtitle_alias, set())
        if source_name in {"user_selected", "user_choice"} or override:
            self._source_subtitle_links[subtitle_alias] = set(links)
            for item in current_details:
                if item.get("active"):
                    item["active"] = False
        elif source_name in {"auto_discovered", "subtitle_auto_link", "automatic"}:
            self._source_subtitle_links[subtitle_alias] = set(links)
            for item in current_details:
                if item.get("active"):
                    item["active"] = False
        else:
            self._source_subtitle_links.setdefault(subtitle_alias, set()).update(links)

        details = self._source_subtitle_provenance.setdefault(subtitle_alias, [])
        for kind, alias in links:
            details.append(
                {
                    "kind": kind,
                    "alias": alias,
                    "source": source_name,
                    "submission_record_id": record_id if kind == "record" else "",
                    "active": True,
                    "override": bool(override or source_name in {"user_selected", "user_choice"}),
                }
            )
        if not links:
            self._source_subtitle_links.pop(subtitle_alias, None)
        return old_active != links

    def source_subtitle_links(
        self, subtitle_path: str | None = None
    ) -> tuple[dict[str, object], ...]:
        """Return defensive plain mappings for active and historical source edges."""
        aliases = (
            (normalize_path_alias(subtitle_path),)
            if subtitle_path is not None
            else tuple(self._source_subtitle_provenance)
        )
        result: list[dict[str, object]] = []
        for alias in aliases:
            if not alias:
                continue
            for item in self._source_subtitle_provenance.get(alias, ()):
                result.append({"subtitle_path": alias, **dict(item)})
        return tuple(result)

    def translated_title_for_subtitle(
        self, path: str, *, target_language: str = ""
    ) -> str:
        """Look up a source's translated title by explicit or adjacent subtitle path."""
        subtitle_alias = normalize_path_alias(str(path or ""))
        if not subtitle_alias:
            return ""

        def title_for(record_ids: set[str]) -> str:
            if len(record_ids) != 1:
                return ""
            record = self._records.get(next(iter(record_ids)))
            if record is None or not record.path_alias_indexed:
                return ""
            title = record.source.translated_title
            if not title or not title.strip():
                return ""
            requested_language = str(target_language or "")
            title_language = record.translated_title_language
            if (
                requested_language
                and title_language
                and requested_language != title_language
            ):
                return ""
            return title

        # Exact upload selections and producer-declared links have equal, highest
        # priority. Keep the full candidate set so duplicate ownership is visible.
        explicit_ids = {
            record.record_id
            for record in self._records.values()
            if record.path_alias_indexed
            and any(
                normalize_path_alias(str(track.path or "")) == subtitle_alias
                for track in record.upload_selection.subtitles
            )
        }
        source_links = self._source_subtitle_links.get(subtitle_alias, set())
        for kind, source_alias in source_links:
            if kind == "path":
                linked_ids = self._path_aliases.get(source_alias, set())
            elif kind == "url":
                linked_ids = self._url_aliases.get(source_alias, set())
            elif kind == "record":
                linked_ids = {source_alias} if source_alias in self._records else set()
            else:
                continue
            live_ids = {
                record_id
                for record_id in linked_ids
                if (record := self._records.get(record_id)) is not None
                and record.path_alias_indexed
            }
            # A producer link is an explicit claim. Never replace a missing source
            # with a same-named neighbor while metadata is still arriving or gone.
            if not live_ids:
                return ""
            explicit_ids.update(live_ids)
        if explicit_ids:
            return title_for(explicit_ids)

        def media_aliases(record: SubmissionRecord) -> set[str]:
            values = [
                record.metadata.media_path if record.metadata is not None else "",
                record.upload_selection.video_path,
                *record.path_aliases,
            ]
            aliases: set[str] = set()
            for raw_value in values:
                raw = str(raw_value or "")
                if not raw or normalize_url_alias(raw):
                    continue
                alias = normalize_path_alias(raw)
                if alias:
                    aliases.add(alias)
            return aliases

        nearby_ids: set[str] = set()
        for record in self._records.values():
            if not record.path_alias_indexed:
                continue
            for media_alias in media_aliases(record):
                suffix = os.path.splitext(media_alias)[1].casefold()
                if suffix == ".srt":
                    expected_subtitle = media_alias
                elif suffix in VIDEO_SUFFIXES:
                    directory = os.path.dirname(media_alias)
                    media_stem = os.path.splitext(os.path.basename(media_alias))[0]
                    expected_subtitle = normalize_path_alias(
                        os.path.join(directory, f"{media_stem}.srt")
                    )
                else:
                    continue
                if expected_subtitle == subtitle_alias:
                    nearby_ids.add(record.record_id)
        if nearby_ids:
            return title_for(nearby_ids)

        subtitle_directory = os.path.dirname(subtitle_alias)
        subtitle_filename = os.path.basename(subtitle_alias)
        subtitle_extension = os.path.splitext(subtitle_filename)[1].casefold()
        if subtitle_extension != ".srt":
            return ""
        subtitle_stem = os.path.splitext(subtitle_filename)[0]
        language_match = _LANGUAGE_SUBTITLE_STEM_RE.fullmatch(subtitle_stem)
        if language_match is None:
            return ""
        requested_stem = os.path.normcase(language_match.group("stem"))
        language_ids: set[str] = set()
        for record in self._records.values():
            if not record.path_alias_indexed:
                continue
            for media_alias in media_aliases(record):
                if os.path.splitext(media_alias)[1].casefold() not in VIDEO_SUFFIXES:
                    continue
                if (
                    os.path.normcase(os.path.dirname(media_alias)) == subtitle_directory
                    and os.path.normcase(
                        os.path.splitext(os.path.basename(media_alias))[0]
                    )
                    == requested_stem
                ):
                    language_ids.add(record.record_id)
                    break
        return title_for(language_ids) if language_ids else ""

    def select(self, record_id: str) -> SubmissionRecord:
        record = self._require(record_id)
        if self._current_record_id != record_id:
            previous = self.current
            if previous is not None:
                previous.media_scan_generation += 1
                previous.subtitle_scan_generation += 1
            record.media_scan_generation += 1
            record.subtitle_scan_generation += 1
            self._current_record_id = record_id
        return record

    def ingest_metadata(
        self,
        metadata: VideoMetadata,
        *,
        select_if_empty: bool = True,
        default_archive_meta: ArchiveMeta | None = None,
    ) -> SubmissionRecord:
        """Merge parsed online/embedded metadata by explicit URL or exact path."""
        url_aliases = self._metadata_url_aliases(metadata)
        path_aliases = self._metadata_path_aliases(metadata)
        record = self._locate_for_metadata(url_aliases, path_aliases)
        is_new = record is None

        if record is None:
            source = self._source_from_metadata(metadata)
            defaults = default_archive_meta or ArchiveMeta(title="", tid=0)
            archive_meta = replace(
                defaults,
                title=source.translated_title or source.title,
                desc=source.description,
            )
            record = self._new_record(
                metadata=metadata,
                source=source,
                archive_meta=archive_meta,
                upload_selection=UploadSelection(video_path=metadata.media_path or ""),
            )
            record.title_state.latest_derived = archive_meta.title
            record.description_state.latest_derived = source.description
        else:
            self._merge_metadata(record, metadata)

        for alias in url_aliases:
            self._add_alias(record, alias, self._url_aliases, record.url_aliases)
        for alias in path_aliases:
            self._add_alias(record, alias, self._path_aliases, record.path_aliases)

        if is_new and self._current_record_id is None and select_if_empty:
            self.select(record.record_id)
        return record

    def create_manual(
        self,
        video_path: str = "",
        *,
        archive_meta: ArchiveMeta | None = None,
        upload_selection: UploadSelection | None = None,
        select: bool = True,
        reuse_existing_path: bool = True,
    ) -> SubmissionRecord:
        """Create a manual record, reusing only an exact normalized path match."""
        selection = upload_selection or UploadSelection(video_path=video_path)
        if video_path and not selection.video_path:
            selection = replace(selection, video_path=video_path)
        path = selection.video_path or video_path
        if reuse_existing_path and path:
            existing = self.find_by_path(path)
            if existing is not None:
                if select:
                    self.select(existing.record_id)
                return existing

        meta = _freeze_meta(archive_meta or ArchiveMeta(title="", tid=0))
        selection = _freeze_selection(selection)
        record = self._new_record(
            metadata=None,
            source=SourceEdits(),
            archive_meta=meta,
            upload_selection=selection,
        )
        record.title_state = FollowState(
            following=not bool(meta.title), manual=bool(meta.title), latest_derived=meta.title
        )
        record.description_state = FollowState(
            following=not bool(meta.desc), manual=bool(meta.desc), latest_derived=meta.desc
        )
        if path:
            self._add_path_alias(record, path)
        if path:
            record.manually_edited_selection_fields.add("video_path")
        if select or self._current_record_id is None:
            self.select(record.record_id)
        return record

    def ensure_local_source(
        self,
        media_path: str,
        *,
        metadata: VideoMetadata | None = None,
        search_root: str = "",
        select_if_empty: bool = True,
        default_archive_meta: ArchiveMeta | None = None,
    ) -> SubmissionRecord:
        """Create or update an exact-path local source without marking it manual."""
        path = str(media_path or "").strip()
        if not path:
            raise ValueError("media_path must be a non-empty local path")
        record = self.find_by_path(path)
        if record is None:
            selection = UploadSelection(video_path=path)
            record = self._new_record(
                metadata=None,
                source=SourceEdits(),
                archive_meta=_freeze_meta(
                    default_archive_meta or ArchiveMeta(title="", tid=0)
                ),
                upload_selection=selection,
            )
            record.title_state = FollowState()
            record.description_state = FollowState()
            self._add_path_alias(record, path)
            if self._current_record_id is None and select_if_empty:
                self.select(record.record_id)
        if metadata is not None:
            incoming = metadata
            if not str(getattr(incoming, "media_path", "") or ""):
                incoming = replace(incoming, media_path=path)
            self._merge_metadata(record, incoming)
            for alias in self._metadata_url_aliases(incoming):
                self._add_alias(record, alias, self._url_aliases, record.url_aliases)
            for alias in self._metadata_path_aliases(incoming):
                self._add_alias(record, alias, self._path_aliases, record.path_aliases)
        if search_root and not record.search_root:
            record.search_root = str(search_root)
        if self._current_record_id is None and select_if_empty:
            self.select(record.record_id)
        return record

    def set_persisted_ui_state(
        self,
        record_id: str,
        *,
        form_snapshot: object | None = None,
        recommendation_context: object | None = None,
        recommendation_candidates: Mapping[str, RecommendationCandidate] | None = None,
    ) -> SubmissionRecord:
        """Attach decoded GUI-owned state through the public record boundary."""
        record = self._require(record_id)
        record.form_snapshot = form_snapshot
        record.recommendation_context = recommendation_context
        if recommendation_candidates is not None:
            record.recommendation_candidates = dict(recommendation_candidates)
        return record

    def export_state(
        self,
        *,
        ui_state: Mapping[str, Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        """Export the durable, JSON-compatible model state in display order.

        GUI snapshots are supplied as already encoded plain mappings; Qt objects
        are never inspected or serialized by this domain model.
        """
        records: list[dict[str, object]] = []
        for record in self._records.values():
            item: dict[str, object] = {
                "record_id": record.record_id,
                "metadata": _encode_video_metadata(record.metadata),
                "source": {
                    "title": record.source.title,
                    "url": _safe_source_url(record.source.url),
                    "translated_title": record.source.translated_title,
                    "uploader": record.source.uploader,
                    "handle": record.source.handle,
                    "description": record.source.description,
                    "manually_edited_fields": sorted(record.source.manually_edited_fields),
                },
                "archive_meta": _encode_archive_meta(record.archive_meta),
                "upload_selection": _encode_upload_selection(record.upload_selection),
                "draft_id": record.draft_id,
                "task_id": record.task_id,
                "title_state": _encode_follow_state(record.title_state),
                "description_state": _encode_follow_state(record.description_state),
                "archive_source_manually_edited": record.archive_source_manually_edited,
                "source_language": record.source_language,
                "target_language": record.target_language,
                "translated_title_language": record.translated_title_language,
                "search_root": _safe_local_path(record.search_root),
                "manually_edited_selection_fields": sorted(record.manually_edited_selection_fields),
                "url_aliases": sorted(
                    value for value in record.url_aliases if _safe_source_url(value)
                ),
                "path_aliases": sorted(record.path_aliases),
                "path_alias_indexed": record.path_alias_indexed,
                "ui_state": dict((ui_state or {}).get(record.record_id, {})),
            }
            records.append(item)
        return {
            "version": 1,
            "session_revision": 0,
            "active_record_id": self._current_record_id,
            "records": records,
            "source_subtitle_links": [
                encoded
                for item in self.source_subtitle_links()
                if (encoded := _encode_source_subtitle_link(item)) is not None
            ],
        }

    def restore_state(
        self,
        state: Mapping[str, object],
        *,
        ui_state_restorer=None,
    ) -> None:
        """Rebuild stable identities and aliases, assigning fresh generations."""
        from subforge_app.video_submission_session_store import _validate_session
        # Export without a GUI codec is also supported by the public model API.
        import copy
        checked = copy.deepcopy(dict(state))
        if set(checked) != {"version", "session_revision", "active_record_id", "records", "source_subtitle_links"}:
            raise ValueError("unknown or missing session fields")
        for raw in checked.get("records", ()):
            if isinstance(raw, dict) and raw.get("ui_state") == {}:
                raw["ui_state"] = {"form_snapshot": None, "recommendation_context": None, "recommendation_candidates": {}}
        error = _validate_session(checked)
        if error:
            raise ValueError(error)
        staged = VideoSubmissionSession()
        staged._next_generation = self._next_generation
        staged._restore_state_in_place(state, ui_state_restorer=ui_state_restorer)
        # Do not partially clear the live session if a malformed record fails.
        # New generations also remain above every token issued by this instance.
        self.__dict__ = staged.__dict__

    def _restore_state_in_place(
        self,
        state: Mapping[str, object],
        *,
        ui_state_restorer=None,
    ) -> None:
        """Decode into a fresh staging instance before atomic publication."""
        if type(state.get("version")) is not int or state["version"] != 1:
            raise ValueError("unsupported video submission session version")
        raw_records = state.get("records", ())
        if not isinstance(raw_records, (tuple, list)):
            raise ValueError("records must be a list")
        self._records.clear()
        self._url_aliases.clear()
        self._path_aliases.clear()
        self._source_subtitle_links.clear()
        self._source_subtitle_provenance.clear()
        self._draft_ids.clear()
        self._task_ids.clear()
        self._current_record_id = None
        restored_ui: list[tuple[str, Mapping[str, object]]] = []
        for raw in raw_records:
            if not isinstance(raw, Mapping):
                raise ValueError("record must be an object")
            record_id = str(raw.get("record_id", "") or "").strip()
            if not record_id or record_id in self._records:
                raise ValueError("invalid or duplicate record identity")
            metadata = _decode_video_metadata(raw.get("metadata"))
            source_data = raw.get("source", {})
            source_data = source_data if isinstance(source_data, Mapping) else {}
            source = SourceEdits(
                title=str(source_data.get("title", "") or ""),
                url=_safe_source_url(source_data.get("url", "")),
                translated_title=str(source_data.get("translated_title", "") or ""),
                uploader=str(source_data.get("uploader", "") or ""),
                handle=str(source_data.get("handle", "") or ""),
                description=str(source_data.get("description", "") or ""),
                manually_edited_fields={
                    str(value) for value in source_data.get("manually_edited_fields", ())
                    if str(value) in SOURCE_FIELDS
                },
            )
            archive = _decode_archive_meta(raw.get("archive_meta"))
            selection = _decode_upload_selection(raw.get("upload_selection"))
            record = self._new_record(
                metadata=metadata,
                source=source,
                archive_meta=archive,
                upload_selection=selection,
                record_id=record_id,
                path_alias_indexed=bool(raw.get("path_alias_indexed", True)),
            )
            record.draft_id = _optional_text(raw.get("draft_id"))
            record.task_id = _optional_text(raw.get("task_id"))
            record.title_state = _decode_follow_state(raw.get("title_state"))
            record.description_state = _decode_follow_state(raw.get("description_state"))
            record.archive_source_manually_edited = bool(
                raw.get("archive_source_manually_edited", False)
            )
            record.source_language = str(raw.get("source_language", "") or "")
            record.target_language = str(raw.get("target_language", "") or "")
            record.translated_title_language = str(
                raw.get("translated_title_language", "") or ""
            )
            record.search_root = _safe_local_path(raw.get("search_root", ""))
            record.manually_edited_selection_fields = {
                str(value) for value in raw.get("manually_edited_selection_fields", ())
                if str(value) in SELECTION_FIELDS
            }
            record.media_scan_pending = False
            record.media_scan_generation = 0
            record.subtitle_scan_generation = 0
            record.request_revision = 0
            record.content_revision = 0
            record.recommendation_revision = 0
            if record.metadata is not None:
                for alias in self._metadata_url_aliases(record.metadata):
                    self._add_alias(record, alias, self._url_aliases, record.url_aliases)
                for alias in self._metadata_path_aliases(record.metadata):
                    self._add_alias(record, alias, self._path_aliases, record.path_aliases)
            for raw_alias in raw.get("url_aliases", ()):
                alias = _safe_source_url(raw_alias)
                if alias:
                    self._add_alias(record, normalize_url_alias(alias), self._url_aliases, record.url_aliases)
            if record.path_alias_indexed:
                for raw_alias in raw.get("path_aliases", ()):
                    alias = normalize_path_alias(str(raw_alias or ""))
                    if alias:
                        self._add_alias(record, alias, self._path_aliases, record.path_aliases)
                if record.upload_selection.video_path:
                    self._add_path_alias(record, record.upload_selection.video_path)
            if record.draft_id:
                self._draft_ids[record.draft_id] = record.record_id
            if record.task_id:
                self._task_ids[record.task_id] = record.record_id
            # Typed recommendation candidates are restored by the GUI codec.
            ui = raw.get("ui_state")
            if isinstance(ui, Mapping):
                restored_ui.append((record_id, ui))

        raw_links = state.get("source_subtitle_links", ())
        if isinstance(raw_links, (tuple, list)):
            for item in raw_links:
                if not isinstance(item, Mapping):
                    continue
                subtitle = normalize_path_alias(str(item.get("subtitle_path", "") or ""))
                kind = str(item.get("kind", "") or "")
                alias = str(item.get("alias", "") or "")
                source = str(item.get("source", "producer") or "producer")
                if not subtitle or kind not in {"path", "url", "record"} or not alias:
                    continue
                if kind == "path":
                    alias = normalize_path_alias(alias)
                elif kind == "url":
                    alias = normalize_url_alias(alias)
                    if not _safe_source_url(alias):
                        continue
                self._source_subtitle_provenance.setdefault(subtitle, []).append(
                    {
                        "kind": kind,
                        "alias": alias,
                        "source": source,
                        "submission_record_id": str(item.get("submission_record_id", "") or ""),
                        "active": bool(item.get("active", True)),
                        "override": bool(item.get("override", False)),
                    }
                )
                if bool(item.get("active", True)):
                    self._source_subtitle_links.setdefault(subtitle, set()).add((kind, alias))
        active = str(state.get("active_record_id", "") or "")
        if active in self._records:
            self._current_record_id = active
        elif self._records:
            self._current_record_id = next(iter(self._records))
        if ui_state_restorer is not None:
            for record_id, ui in restored_ui:
                ui_state_restorer(record_id, ui)

    def create_draft(
        self,
        draft_id: str,
        archive_meta: ArchiveMeta,
        upload_selection: UploadSelection,
        *,
        metadata: VideoMetadata | None = None,
        task_id: str | None = None,
        source_edits: SourceEdits | None = None,
        source_language: str = "",
        target_language: str = "",
        search_root: str = "",
        select: bool = True,
    ) -> SubmissionRecord:
        """Load a draft as its own identity, independent of its video path/URL."""
        if not draft_id:
            raise ValueError("draft_id must be a non-empty string")
        existing_id = self._draft_ids.get(draft_id)
        if existing_id is not None and existing_id in self._records:
            record = self._records[existing_id]
            self.update_submission_snapshot(
                record.record_id,
                archive_meta,
                upload_selection,
                manual_text_fields=FINAL_TEXT_FIELDS,
                manual_selection_fields=SELECTION_FIELDS,
            )
            record.task_id = task_id
            if task_id:
                self._task_ids[task_id] = record.record_id
            if select:
                self.select(record.record_id)
            return record

        meta = _freeze_meta(archive_meta)
        selection = _freeze_selection(upload_selection)
        record = self._new_record(
            metadata=metadata,
            source=(
                self._copy_source_edits(source_edits)
                if source_edits is not None
                else self._source_from_metadata(metadata)
            ),
            archive_meta=meta,
            upload_selection=selection,
            draft_id=draft_id,
            task_id=task_id,
            path_alias_indexed=False,
        )
        record.source_language = source_language
        record.target_language = target_language
        record.search_root = search_root
        record.title_state = FollowState(False, True, meta.title)
        record.description_state = FollowState(False, True, meta.desc)
        record.archive_source_manually_edited = True
        record.manually_edited_selection_fields.update(SELECTION_FIELDS)
        self._draft_ids[draft_id] = record.record_id
        if task_id:
            self._task_ids[task_id] = record.record_id
        if select or self._current_record_id is None:
            self.select(record.record_id)
        return record

    def create_task(
        self,
        task_id: str,
        archive_meta: ArchiveMeta,
        upload_selection: UploadSelection,
        *,
        metadata: VideoMetadata | None = None,
        source_edits: SourceEdits | None = None,
        select: bool = True,
    ) -> SubmissionRecord:
        """Load a failed-task snapshot without identifying it by its media path."""
        if not task_id:
            raise ValueError("task_id must be a non-empty string")
        existing_id = self._task_ids.get(task_id)
        if existing_id is not None and existing_id in self._records:
            record = self._records[existing_id]
            self.update_submission_snapshot(
                record.record_id,
                archive_meta,
                upload_selection,
                manual_text_fields=FINAL_TEXT_FIELDS,
                manual_selection_fields=SELECTION_FIELDS,
            )
            if select:
                self.select(record.record_id)
            return record

        meta = _freeze_meta(archive_meta)
        selection = _freeze_selection(upload_selection)
        record = self._new_record(
            metadata=metadata,
            source=(
                self._copy_source_edits(source_edits)
                if source_edits is not None
                else self._source_from_metadata(metadata)
            ),
            archive_meta=meta,
            upload_selection=selection,
            task_id=task_id,
            path_alias_indexed=False,
        )
        record.title_state = FollowState(False, True, meta.title)
        record.description_state = FollowState(False, True, meta.desc)
        record.archive_source_manually_edited = True
        record.manually_edited_selection_fields.update(SELECTION_FIELDS)
        self._task_ids[task_id] = record.record_id
        if select or self._current_record_id is None:
            self.select(record.record_id)
        return record

    def associate_draft(
        self, record_id: str, draft_id: str, task_id: str | None = None
    ) -> SubmissionRecord:
        """Associate a live record with a successfully saved draft identity.

        Draft identity is independent of video path identity.  If ``task_id`` is
        provided, it is associated with the same record; omitting it preserves
        any existing task association.
        """
        if not draft_id:
            raise ValueError("draft_id must be a non-empty string")
        if task_id == "":
            raise ValueError("task_id must be None or a non-empty string")
        record = self._require(record_id)

        draft_owner = self._draft_ids.get(draft_id)
        if draft_owner is not None and draft_owner != record_id:
            raise ValueError(f"draft_id {draft_id!r} is already associated with another record")
        if task_id is not None:
            task_owner = self._task_ids.get(task_id)
            if task_owner is not None and task_owner != record_id:
                raise ValueError(f"task_id {task_id!r} is already associated with another record")

        old_draft_id = record.draft_id
        if old_draft_id and old_draft_id != draft_id:
            if self._draft_ids.get(old_draft_id) == record_id:
                del self._draft_ids[old_draft_id]
        record.draft_id = draft_id
        record.archive_source_manually_edited = True
        self._draft_ids[draft_id] = record_id

        if task_id is not None:
            old_task_id = record.task_id
            if old_task_id and old_task_id != task_id:
                if self._task_ids.get(old_task_id) == record_id:
                    del self._task_ids[old_task_id]
            record.task_id = task_id
            self._task_ids[task_id] = record_id
        return record

    def disassociate_draft(self, record_id: str, draft_id: str | None = None) -> SubmissionRecord:
        """Release a draft identity after it has been promoted for publishing."""
        record = self._require(record_id)
        current_draft_id = record.draft_id
        if current_draft_id is None or (
            draft_id is not None and current_draft_id != draft_id
        ):
            return record
        if self._draft_ids.get(current_draft_id) == record_id:
            del self._draft_ids[current_draft_id]
        record.draft_id = None
        return record

    def update_source_edits(
        self,
        record_id: str,
        changes: Mapping[str, str] | None = None,
        *,
        manual: bool = True,
        overwrite_manual: bool = False,
        **fields: str,
    ) -> SubmissionRecord:
        """Update source fields without coupling them to final submission text."""
        record = self._require(record_id)
        updates = dict(changes or {})
        updates.update(fields)
        unknown = updates.keys() - SOURCE_FIELDS
        if unknown:
            raise KeyError(f"Unknown source fields: {', '.join(sorted(unknown))}")
        changed = False
        for name, value in updates.items():
            value = str(value)
            if (
                not manual
                and not overwrite_manual
                and name in record.source.manually_edited_fields
            ):
                continue
            old = getattr(record.source, name)
            if old != value:
                setattr(record.source, name, value)
                changed = True
            if (
                name == "translated_title"
                and record.translated_title_language != record.target_language
            ):
                record.translated_title_language = record.target_language
                changed = True
            if manual and name not in record.source.manually_edited_fields:
                record.source.manually_edited_fields.add(name)
                changed = True
        if changed:
            record.content_revision += 1
        return record

    def update_submission_snapshot(
        self,
        record_id: str,
        archive_meta: ArchiveMeta,
        upload_selection: UploadSelection,
        *,
        manual_text_fields: Iterable[str] = (),
        manual_selection_fields: Iterable[str] = (),
    ) -> SubmissionRecord:
        """Atomically replace the final form snapshot and record manual fields."""
        record = self._require(record_id)
        text_fields = set(manual_text_fields)
        selection_fields = set(manual_selection_fields)
        unknown_text = text_fields - FINAL_TEXT_FIELDS
        unknown_selection = selection_fields - SELECTION_FIELDS
        if unknown_text:
            raise KeyError(f"Unknown final text fields: {', '.join(sorted(unknown_text))}")
        if unknown_selection:
            raise KeyError(
                f"Unknown selection fields: {', '.join(sorted(unknown_selection))}"
            )
        new_meta = _freeze_meta(archive_meta)
        new_selection = _freeze_selection(upload_selection)
        changed = new_meta != record.archive_meta or new_selection != record.upload_selection
        record.archive_meta = new_meta
        record.upload_selection = new_selection
        for name in text_fields:
            state = self._text_state(record, name)
            changed = state.set_manual() or changed
        for name in selection_fields:
            if name not in record.manually_edited_selection_fields:
                record.manually_edited_selection_fields.add(name)
                changed = True
        if changed:
            record.content_revision += 1
        self._sync_record_path_alias(record)
        return record

    def edit_final_text(self, record_id: str, field_name: str, value: str) -> SubmissionRecord:
        """Apply a user edit and protect that field, including an intentional blank."""
        self._check_text_field(field_name)
        record = self._require(record_id)
        state = self._text_state(record, field_name)
        old_value = self._meta_text(record.archive_meta, field_name)
        new_value = str(value)
        state_changed = state.set_manual()
        if old_value != new_value or state_changed:
            record.archive_meta = replace(record.archive_meta, **{self._meta_name(field_name): new_value})
            record.content_revision += 1
        return record

    def edit_archive_source(self, record_id: str, value: str) -> SubmissionRecord:
        """Protect a manually edited final reprint source, including blank text."""
        record = self._require(record_id)
        new_value = str(value)
        changed = (
            record.archive_meta.source != new_value
            or not record.archive_source_manually_edited
        )
        if changed:
            record.archive_meta = replace(record.archive_meta, source=new_value)
            record.archive_source_manually_edited = True
            record.content_revision += 1
        return record

    def fill_archive_source_if_missing(
        self, record_id: str, value: str
    ) -> SubmissionRecord:
        """Fill a missing reprint source without replacing an explicit blank."""
        record = self._require(record_id)
        source = str(value or "").strip()
        if (
            not source
            or record.archive_meta.copyright != 2
            or record.archive_meta.source.strip()
            or record.archive_source_manually_edited
            or record.draft_id
            or record.task_id
        ):
            return record
        record.archive_meta = replace(record.archive_meta, source=source)
        record.content_revision += 1
        return record

    def update_derived_text(
        self, record_id: str, field_name: str, value: str
    ) -> SubmissionRecord:
        """Store a newly rendered value and update the final field only if following."""
        self._check_text_field(field_name)
        record = self._require(record_id)
        state = self._text_state(record, field_name)
        new_value = str(value)
        changed = state.latest_derived != new_value
        state.latest_derived = new_value
        if state.following and self._meta_text(record.archive_meta, field_name) != new_value:
            record.archive_meta = replace(
                record.archive_meta, **{self._meta_name(field_name): new_value}
            )
            changed = True
        if changed:
            record.content_revision += 1
        return record

    def reapply_fields(
        self,
        record_id: str,
        fields: Iterable[str],
        *,
        derived_values: Mapping[str, str] | None = None,
    ) -> SubmissionRecord:
        """Resume following for only the requested final title/description fields."""
        record = self._require(record_id)
        names = set(fields)
        unknown = names - FINAL_TEXT_FIELDS
        if unknown:
            raise KeyError(f"Unknown final text fields: {', '.join(sorted(unknown))}")
        supplied = dict(derived_values or {})
        unknown_values = supplied.keys() - FINAL_TEXT_FIELDS
        if unknown_values:
            raise KeyError(f"Unknown derived fields: {', '.join(sorted(unknown_values))}")
        changed = False
        new_meta = record.archive_meta
        for name in names:
            state = self._text_state(record, name)
            if name in supplied:
                value = str(supplied[name])
                if state.latest_derived != value:
                    state.latest_derived = value
                    changed = True
            changed = state.set_following() or changed
            value = state.latest_derived
            if self._meta_text(new_meta, name) != value:
                new_meta = replace(new_meta, **{self._meta_name(name): value})
                changed = True
        if changed:
            record.archive_meta = new_meta
            record.content_revision += 1
        return record

    def set_media_context(
        self,
        record_id: str,
        *,
        source_language: str | None = None,
        target_language: str | None = None,
        search_root: str | None = None,
    ) -> SubmissionRecord:
        """Store per-record language/search context and invalidate affected work."""
        record = self._require(record_id)
        text_changed = False
        scan_changed = False
        if source_language is not None and source_language != record.source_language:
            record.source_language = source_language
            text_changed = True
        if target_language is not None and target_language != record.target_language:
            record.target_language = target_language
            text_changed = True
        if search_root is not None and search_root != record.search_root:
            record.search_root = search_root
            scan_changed = True
        if text_changed:
            record.content_revision += 1
        if scan_changed:
            record.media_scan_generation += 1
            record.subtitle_scan_generation += 1
        return record

    def begin_request(self, record_id: str | None = None) -> RequestToken:
        record = self._require(record_id or self._current_record_id or "")
        record.request_revision += 1
        return RequestToken(
            record_id=record.record_id,
            generation=record.generation,
            request_revision=record.request_revision,
            content_revision=record.content_revision,
        )

    def request_is_current(self, token: RequestToken) -> bool:
        record = self._records.get(token.record_id)
        return bool(
            record is not None
            and record.generation == token.generation
            and record.request_revision == token.request_revision
            and record.content_revision == token.content_revision
        )

    def begin_media_scan(
        self, record_id: str | None = None, *, channel: str = "media"
    ) -> MediaScanToken:
        record = self._require(record_id or self._current_record_id or "")
        if channel == "media":
            record.media_scan_generation += 1
            scan_generation = record.media_scan_generation
        elif channel == "subtitle":
            record.subtitle_scan_generation += 1
            scan_generation = record.subtitle_scan_generation
        else:
            raise ValueError("channel must be 'media' or 'subtitle'")
        return MediaScanToken(
            record_id=record.record_id,
            generation=record.generation,
            media_scan_generation=scan_generation,
            channel=channel,
        )

    def media_scan_is_current(self, token: MediaScanToken) -> bool:
        record = self._records.get(token.record_id)
        if record is None:
            return False
        scan_generation = (
            record.subtitle_scan_generation
            if token.channel == "subtitle"
            else record.media_scan_generation
        )
        return bool(
            self._current_record_id == token.record_id
            and record.generation == token.generation
            and scan_generation == token.media_scan_generation
        )

    def invalidate_media_scan(self, record_id: str | None = None) -> None:
        record = self._require(record_id or self._current_record_id or "")
        record.media_scan_generation += 1
        record.subtitle_scan_generation += 1

    def set_recommendation(
        self,
        record_id: str,
        candidate: RecommendationCandidate,
        *,
        token: RequestToken | None = None,
        manual: bool = False,
    ) -> bool:
        """Store one recommendation, rejecting it when its request is obsolete."""
        record = self._require(record_id)
        if token is not None and (
            token.record_id != record_id or not self.request_is_current(token)
        ):
            return False
        record.recommendation_revision += 1
        record.recommendation_candidates[candidate.kind] = replace(
            candidate, revision=record.recommendation_revision
        )
        if manual:
            # Invalidate in-flight recommendations so they cannot replace an edit.
            record.request_revision += 1
        return True

    def get_recommendation(
        self, record_id: str, kind: str
    ) -> RecommendationCandidate | None:
        record = self.get(record_id)
        return None if record is None else record.recommendation_candidates.get(kind)

    def clear_recommendations(self, record_id: str) -> None:
        record = self._require(record_id)
        record.recommendation_candidates.clear()
        record.recommendation_revision += 1

    def invalidate_recommendation_context(self, record_id: str) -> None:
        """Advance the record-local input revision without discarding candidates."""
        record = self._require(record_id)
        record.recommendation_revision += 1

    def snapshot(self, record_id: str | None = None) -> SubmissionSnapshot:
        record = self._require(record_id or self._current_record_id or "")
        # DTOs are frozen and container members were copied to tuples on entry.
        return SubmissionSnapshot(
            record_id=record.record_id,
            generation=record.generation,
            content_revision=record.content_revision,
            meta=record.archive_meta,
            selection=record.upload_selection,
        )

    def remove(self, record_id: str) -> SubmissionRecord:
        """Remove only the in-memory record and aliases; never touch files or drafts."""
        record = self._require(record_id)
        ids = list(self._records)
        index = ids.index(record_id)
        del self._records[record_id]
        removed_path_aliases = set(record.path_aliases)
        removed_url_aliases = set(record.url_aliases)
        self._drop_aliases(record, self._url_aliases)
        self._drop_aliases(record, self._path_aliases)
        if record.draft_id and self._draft_ids.get(record.draft_id) == record_id:
            del self._draft_ids[record.draft_id]
        if record.task_id and self._task_ids.get(record.task_id) == record_id:
            del self._task_ids[record.task_id]
        for subtitle, details in self._source_subtitle_provenance.items():
            for item in details:
                if (item.get("submission_record_id") == record_id
                    or (item.get("kind") == "record" and item.get("alias") == record_id)
                    or (item.get("kind") == "path" and item.get("alias") in removed_path_aliases)
                    or (item.get("kind") == "url" and item.get("alias") in removed_url_aliases)):
                    item["active"] = False
            self._source_subtitle_links[subtitle] = {(item["kind"], item["alias"]) for item in details if item.get("active")}
        record.request_revision += 1
        record.media_scan_generation += 1
        record.subtitle_scan_generation += 1
        if self._current_record_id == record_id:
            remaining = list(self._records)
            self._current_record_id = (
                remaining[min(index, len(remaining) - 1)] if remaining else None
            )
            if self._current_record_id is not None:
                next_record = self._records[self._current_record_id]
                next_record.media_scan_generation += 1
                next_record.subtitle_scan_generation += 1
        return record

    def relocate_media(self, moved_paths: Mapping[str, str]) -> tuple[str, ...]:
        """Apply only explicit old-to-new path mappings, preserving record identity."""
        lookup = {
            normalize_path_alias(old): new
            for old, new in moved_paths.items()
            if old and new and normalize_path_alias(old) != normalize_path_alias(new)
        }
        if not lookup:
            return ()
        relocated: dict[str, list[dict[str, object]]] = {}
        for subtitle, details in self._source_subtitle_provenance.items():
            new_subtitle = normalize_path_alias(lookup.get(subtitle, subtitle))
            # Explicit relocation preserves the old subtitle spelling as an
            # alias; both aliases have their own durable provenance rows.
            if new_subtitle != subtitle:
                relocated.setdefault(subtitle, []).extend(dict(item) for item in details)
            moved_details = []
            for raw in details:
                item = dict(raw)
                if item.get("kind") == "path":
                    item["alias"] = normalize_path_alias(lookup.get(item["alias"], item["alias"]))
                moved_details.append(item)
            relocated.setdefault(new_subtitle, []).extend(moved_details)
        self._source_subtitle_provenance = relocated
        self._source_subtitle_links = {
            subtitle: {(item["kind"], item["alias"]) for item in details if item.get("active")}
            for subtitle, details in relocated.items()
        }
        changed_ids: list[str] = []
        for record in self._records.values():
            old_meta_path = (
                record.metadata.media_path if record.metadata is not None else ""
            )
            targets: dict[str, str] = {}
            if old_meta_path and normalize_path_alias(old_meta_path) in lookup:
                targets[normalize_path_alias(old_meta_path)] = lookup[
                    normalize_path_alias(old_meta_path)
                ]
            for path in (
                record.upload_selection.video_path,
                record.archive_meta.cover_path,
                *(track.path for track in record.upload_selection.subtitles),
            ):
                normalized = normalize_path_alias(path)
                if normalized and normalized in lookup:
                    targets[normalized] = lookup[normalized]
            if not targets:
                continue

            def moved(path: str) -> str:
                return targets.get(normalize_path_alias(path), path)

            if record.metadata is not None and old_meta_path:
                new_path = moved(old_meta_path)
                if new_path != old_meta_path:
                    key = record.metadata.key
                    if normalize_path_alias(key) == normalize_path_alias(old_meta_path):
                        key = new_path
                    record.metadata = replace(
                        record.metadata, key=key, media_path=new_path
                    )
                    if record.path_alias_indexed:
                        self._add_path_alias(record, old_meta_path)
                        self._add_path_alias(record, new_path)

            old_selection = record.upload_selection
            new_selection = replace(
                old_selection,
                video_path=moved(old_selection.video_path),
                subtitles=tuple(
                    replace(track, path=moved(track.path))
                    for track in old_selection.subtitles
                ),
            )
            old_meta = record.archive_meta
            new_meta = replace(old_meta, cover_path=moved(old_meta.cover_path))
            if new_selection != old_selection or new_meta != old_meta:
                record.upload_selection = _freeze_selection(new_selection)
                record.archive_meta = _freeze_meta(new_meta)
                self._sync_record_path_alias(record)
            record.media_scan_generation += 1
            record.subtitle_scan_generation += 1
            changed_ids.append(record.record_id)
        return tuple(changed_ids)

    def _new_record(
        self,
        *,
        metadata: VideoMetadata | None,
        source: SourceEdits,
        archive_meta: ArchiveMeta,
        upload_selection: UploadSelection,
        draft_id: str | None = None,
        task_id: str | None = None,
        path_alias_indexed: bool = True,
        record_id: str | None = None,
    ) -> SubmissionRecord:
        self._next_generation += 1
        record = SubmissionRecord(
            record_id=str(record_id or uuid4().hex),
            generation=self._next_generation,
            metadata=metadata,
            source=source,
            archive_meta=_freeze_meta(archive_meta),
            upload_selection=_freeze_selection(upload_selection),
            draft_id=draft_id,
            task_id=task_id,
            path_alias_indexed=path_alias_indexed,
        )
        self._records[record.record_id] = record
        return record

    def _locate_for_metadata(
        self, url_aliases: set[str], path_aliases: set[str]
    ) -> SubmissionRecord | None:
        url_ids = {
            record_id
            for alias in url_aliases
            for record_id in self._url_aliases.get(alias, ())
            if record_id in self._records
        }
        if len(url_ids) == 1:
            # A URL is a stronger identity than a conflicting path; keep both
            # path owners visible as aliases instead of merging by assumption.
            return self._records[next(iter(url_ids))]
        if url_ids:
            return None
        path_ids = {
            record_id
            for alias in path_aliases
            for record_id in self._path_aliases.get(alias, ())
            if record_id in self._records
        }
        if len(path_ids) == 1:
            return self._records[next(iter(path_ids))]
        return None

    def _merge_metadata(self, record: SubmissionRecord, incoming: VideoMetadata) -> None:
        existing = record.metadata
        if existing is None:
            record.metadata = incoming
            self._apply_metadata_to_source(record.source, incoming)
            return

        old_source_values = self._metadata_source_values(existing)
        new_source_values = self._metadata_source_values(incoming)
        old_media_path = existing.media_path
        online_has_priority = (
            getattr(existing, "origin", "") == "online"
            and getattr(incoming, "origin", "") != "online"
        )
        if online_has_priority:
            merged = replace(
                existing,
                media_path=incoming.media_path or existing.media_path,
                download_root=incoming.download_root or existing.download_root,
            )
        else:
            merged = replace(
                incoming,
                key=incoming.key or existing.key,
                media_path=incoming.media_path or existing.media_path,
                download_root=incoming.download_root or existing.download_root,
            )
        record.metadata = merged

        if not online_has_priority:
            self._apply_metadata_to_source(record.source, incoming)
        if old_source_values != self._metadata_source_values(merged):
            record.content_revision += 1

        # URL reparses after downloading commonly omit the local path. Keep both
        # the record's path and the upload selection if the user chose one already.
        if merged.media_path:
            if record.path_alias_indexed:
                self._add_path_alias(record, merged.media_path)
            selected_path = record.upload_selection.video_path
            selected_was_source_path = bool(
                old_media_path
                and selected_path
                and normalize_path_alias(selected_path)
                == normalize_path_alias(old_media_path)
            )
            if "video_path" not in record.manually_edited_selection_fields and (
                not selected_path or selected_was_source_path
            ):
                record.upload_selection = replace(
                    record.upload_selection, video_path=merged.media_path
                )
            if (
                record.path_alias_indexed
                and old_media_path
                and normalize_path_alias(old_media_path)
                != normalize_path_alias(merged.media_path)
            ):
                self._add_path_alias(record, old_media_path)
        if merged.download_root and not record.search_root:
            record.search_root = merged.download_root

    @staticmethod
    def _source_from_metadata(metadata: VideoMetadata | None) -> SourceEdits:
        if metadata is None:
            return SourceEdits()
        values = VideoSubmissionSession._metadata_source_values(metadata)
        return SourceEdits(**values)

    @staticmethod
    def _copy_source_edits(source: SourceEdits) -> SourceEdits:
        return SourceEdits(
            title=source.title,
            url=source.url,
            translated_title=source.translated_title,
            uploader=source.uploader,
            handle=source.handle,
            description=source.description,
            manually_edited_fields=set(source.manually_edited_fields),
        )

    @staticmethod
    def _metadata_source_values(metadata: VideoMetadata) -> dict[str, str]:
        return {
            "title": _safe_text(getattr(metadata, "title", "")),
            "url": _safe_source_url(getattr(metadata, "source_url", "")),
            "uploader": _safe_text(getattr(metadata, "uploader", "")),
            "handle": _safe_text(getattr(metadata, "handle", "")),
            "description": _safe_text(getattr(metadata, "description", "")),
        }

    @classmethod
    def _apply_metadata_to_source(
        cls, source: SourceEdits, metadata: VideoMetadata
    ) -> None:
        for name, value in cls._metadata_source_values(metadata).items():
            if name not in source.manually_edited_fields:
                setattr(source, name, value)

    @staticmethod
    def _metadata_url_aliases(metadata: VideoMetadata) -> set[str]:
        aliases = set()
        for value in (getattr(metadata, "source_url", ""), getattr(metadata, "key", "")):
            alias = normalize_url_alias(str(value or ""))
            if alias:
                aliases.add(alias)
        return aliases

    @staticmethod
    def _metadata_path_aliases(metadata: VideoMetadata) -> set[str]:
        aliases = set()
        for value in (getattr(metadata, "media_path", ""), getattr(metadata, "key", "")):
            raw = str(value or "")
            if raw and not normalize_url_alias(raw):
                alias = normalize_path_alias(raw)
                if alias:
                    aliases.add(alias)
        return aliases

    def _add_path_alias(self, record: SubmissionRecord, path: str) -> None:
        alias = normalize_path_alias(path)
        if alias:
            self._add_alias(record, alias, self._path_aliases, record.path_aliases)

    @staticmethod
    def _add_alias(
        record: SubmissionRecord,
        alias: str,
        index: dict[str, set[str]],
        record_aliases: set[str],
    ) -> None:
        if not alias:
            return
        index.setdefault(alias, set()).add(record.record_id)
        record_aliases.add(alias)

    def _drop_aliases(
        self, record: SubmissionRecord, index: dict[str, set[str]]
    ) -> None:
        aliases = record.url_aliases if index is self._url_aliases else record.path_aliases
        for alias in aliases:
            owners = index.get(alias)
            if owners is None:
                continue
            owners.discard(record.record_id)
            if not owners:
                del index[alias]
        aliases.clear()

    def _sync_record_path_alias(self, record: SubmissionRecord) -> None:
        if not record.path_alias_indexed:
            return
        paths = [
            record.upload_selection.video_path,
            record.metadata.media_path if record.metadata is not None else "",
        ]
        for path in paths:
            if path:
                self._add_path_alias(record, path)

    @staticmethod
    def _text_state(record: SubmissionRecord, field_name: str) -> FollowState:
        return record.title_state if field_name == "title" else record.description_state

    @staticmethod
    def _meta_name(field_name: str) -> str:
        return "title" if field_name == "title" else "desc"

    @staticmethod
    def _meta_text(meta: ArchiveMeta, field_name: str) -> str:
        return meta.title if field_name == "title" else meta.desc

    @staticmethod
    def _check_text_field(field_name: str) -> None:
        if field_name not in FINAL_TEXT_FIELDS:
            raise KeyError(f"Expected one of {sorted(FINAL_TEXT_FIELDS)}, got {field_name!r}")

    def _require(self, record_id: str) -> SubmissionRecord:
        try:
            return self._records[record_id]
        except KeyError as exc:
            raise KeyError(f"Unknown submission record: {record_id}") from exc


def _safe_source_url(value: object) -> str:
    from media_source.embedded_metadata import _safe_source_url as sanitize
    return sanitize(value)


def _sensitive_query_key(value: str) -> bool:
    key = str(value).casefold().replace("-", "_")
    return (
        key in {"key", "api_key", "apikey", "token", "access_token", "auth", "authorization", "signature", "sign", "sig", "expires", "expiry", "policy", "credential", "awsaccesskeyid"}
        or "token" in key
        or "signature" in key
        or key.startswith(("x_amz_", "x_goog_", "googleaccessid"))
        or key.endswith(("_auth", "_key", "_sig"))
    )


def _encode_source_subtitle_link(item: Mapping[str, object]) -> dict[str, object] | None:
    kind = str(item.get("kind", "") or "")
    alias = str(item.get("alias", "") or "")
    if kind == "url":
        alias = _safe_source_url(alias)
        if not alias:
            return None
    elif kind == "path":
        alias = _safe_local_path(alias)
        if not alias:
            return None
    elif kind == "record":
        if not alias:
            return None
    else:
        return None
    return {
        "subtitle_path": _safe_local_path(item.get("subtitle_path", "")),
        "kind": kind,
        "alias": alias,
        "source": str(item.get("source", "producer") or "producer"),
        "submission_record_id": str(item.get("submission_record_id", "") or ""),
        "active": bool(item.get("active", True)),
        "override": bool(item.get("override", False)),
    }


def _safe_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _safe_local_path(value: object) -> str:
    raw = _safe_text(value).strip()
    if not raw or normalize_url_alias(raw):
        return ""
    return raw


def _encode_video_metadata(metadata: VideoMetadata | None) -> dict[str, str] | None:
    if metadata is None:
        return None
    key = _safe_text(getattr(metadata, "key", ""))
    safe_key = _safe_local_path(key) or _safe_source_url(key)
    return {
        "key": safe_key,
        "title": _safe_text(getattr(metadata, "title", "")),
        "description": _safe_text(getattr(metadata, "description", "")),
        "source_url": _safe_source_url(getattr(metadata, "source_url", "")),
        "uploader": _safe_text(getattr(metadata, "uploader", "")),
        "handle": _safe_text(getattr(metadata, "handle", "")),
        "media_path": _safe_local_path(getattr(metadata, "media_path", "")),
        "origin": _safe_text(getattr(metadata, "origin", "embedded")),
        "download_root": _safe_local_path(getattr(metadata, "download_root", "")),
    }


def _decode_video_metadata(value: object) -> VideoMetadata | None:
    if not isinstance(value, Mapping):
        return None
    from media_source.embedded_metadata import VideoMetadata as Metadata

    media_path = _safe_local_path(value.get("media_path", ""))
    safe_url = _safe_source_url(value.get("source_url", ""))
    key = _safe_local_path(value.get("key", "")) or _safe_source_url(value.get("key", ""))
    return Metadata(
        key=key or media_path or safe_url,
        title=str(value.get("title", "") or ""),
        description=str(value.get("description", "") or ""),
        source_url=safe_url,
        uploader=str(value.get("uploader", "") or ""),
        handle=str(value.get("handle", "") or ""),
        media_path=media_path,
        origin=str(value.get("origin", "embedded") or "embedded"),
        download_root=_safe_local_path(value.get("download_root", "")),
    )


def _encode_archive_meta(meta: ArchiveMeta) -> dict[str, object]:
    return {
        "title": meta.title,
        "tid": int(meta.tid),
        "tags": list(meta.tags),
        "copyright": int(meta.copyright),
        "source": _safe_archive_source(meta.source),
        "desc": meta.desc,
        "dynamic": meta.dynamic,
        "cover_path": meta.cover_path,
        "dtime": meta.dtime,
        "open_subtitle": bool(meta.open_subtitle),
    }


def _decode_archive_meta(value: object) -> ArchiveMeta:
    if not isinstance(value, Mapping):
        return ArchiveMeta(title="", tid=0)
    try:
        tid = int(value.get("tid", 0))
        copyright_value = int(value.get("copyright", 2))
        dtime_raw = value.get("dtime")
        dtime = int(dtime_raw) if dtime_raw is not None else None
    except (TypeError, ValueError, OverflowError):
        return ArchiveMeta(title="", tid=0)
    tags = value.get("tags", ())
    return ArchiveMeta(
        title=str(value.get("title", "") or ""),
        tid=tid,
        tags=tuple(str(tag) for tag in tags) if isinstance(tags, (list, tuple)) else (),
        copyright=copyright_value,
        source=str(value.get("source", "") or ""),
        desc=str(value.get("desc", "") or ""),
        dynamic=str(value.get("dynamic", "") or ""),
        cover_path=str(value.get("cover_path", "") or ""),
        dtime=dtime,
        open_subtitle=bool(value.get("open_subtitle", False)),
    )


def _encode_upload_selection(selection: UploadSelection) -> dict[str, object]:
    return {
        "video_path": selection.video_path,
        "line": selection.line,
        "threads": selection.threads,
        "subtitles": [
            {"path": track.path, "lan": track.lan} for track in selection.subtitles
        ],
    }


def _decode_upload_selection(value: object) -> UploadSelection:
    if not isinstance(value, Mapping):
        return UploadSelection(video_path="")
    tracks: list[SubtitleTrack] = []
    raw_tracks = value.get("subtitles", ())
    if isinstance(raw_tracks, (list, tuple)):
        for raw in raw_tracks:
            if isinstance(raw, Mapping):
                tracks.append(
                    SubtitleTrack(
                        path=str(raw.get("path", "") or ""),
                        lan=str(raw.get("lan", "") or ""),
                    )
                )
    line = value.get("line")
    threads = value.get("threads")
    try:
        parsed_threads = int(threads) if threads is not None else None
    except (TypeError, ValueError, OverflowError):
        parsed_threads = None
    return UploadSelection(
        video_path=str(value.get("video_path", "") or ""),
        line=str(line) if line is not None else None,
        threads=parsed_threads,
        subtitles=tuple(tracks),
    )


def _encode_follow_state(state: FollowState) -> dict[str, object]:
    return {
        "following": bool(state.following),
        "manual": bool(state.manual),
        "latest_derived": state.latest_derived,
    }


def _decode_follow_state(value: object) -> FollowState:
    if not isinstance(value, Mapping):
        return FollowState()
    return FollowState(
        bool(value.get("following", True)),
        bool(value.get("manual", False)),
        str(value.get("latest_derived", "") or ""),
    )


def _primitive(value: object, depth: int = 0) -> object | None:
    if depth > 12:
        return None
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        import math

        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple)):
        result = [_primitive(item, depth + 1) for item in value]
        return None if any(item is None and raw is not None for item, raw in zip(result, value)) else result
    if isinstance(value, Mapping):
        result = {str(key): _primitive(item, depth + 1) for key, item in value.items()}
        if any(item is None and value[key] is not None for key, item in result.items()):
            return None
        return result
    return None


def _encode_primitive_candidate(candidate: RecommendationCandidate) -> dict[str, object] | None:
    encoded = _primitive(candidate.value)
    if encoded is None and candidate.value is not None:
        return None
    state = candidate.status if candidate.status not in {"pending", "running"} else "expired"
    return {
        "value": encoded,
        "status": state,
        "source": candidate.source,
        "input_signature": candidate.input_signature,
        "revision": int(candidate.revision),
    }


def _decode_primitive_candidate(value: object) -> RecommendationCandidate | None:
    if not isinstance(value, Mapping):
        return None
    payload = value.get("value")
    if _primitive(payload) is None and payload is not None:
        return None
    status = str(value.get("status", "ready") or "ready")
    if status in {"pending", "running"}:
        status = "expired"
    try:
        revision = int(value.get("revision", 0))
    except (TypeError, ValueError, OverflowError):
        revision = 0
    return RecommendationCandidate(
        kind="",
        value=payload,
        status=status,
        source=str(value.get("source", "") or ""),
        input_signature=str(value.get("input_signature", "") or ""),
        revision=revision,
    )


def _optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None
