"""Versioned, atomic local store for video submission work sessions."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import parse_qsl, urlsplit

from core.atomic_replace import writable_replace_target
from subforge_app import local_data_paths


SESSION_VERSION = 1


@dataclass(frozen=True, slots=True)
class VideoSubmissionSessionLoadResult:
    state: Mapping[str, object] | None
    status: str
    detail: str = ""
    source_path: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "missing" or (
            self.state is not None and self.status in {"loaded", "recovered_backup"}
        )


@dataclass(frozen=True, slots=True)
class VideoSubmissionSessionSaveResult:
    ok: bool
    revision: int
    detail: str = ""


class VideoSubmissionSessionStore:
    """Load and atomically replace the independent video-session snapshot.

    A future, unreadable, or corrupt primary file blocks automatic writes so an
    empty in-memory session cannot destroy data the current build cannot decode.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else Path(local_data_paths.VIDEO_SUBMISSION_SESSION_PATH)
        self.backup_path = self.path.with_name(self.path.name + ".bak")
        self._write_blocked = False
        self._block_reason = ""
        self._last_revision = 0

    @property
    def write_blocked(self) -> bool:
        return self._write_blocked

    @property
    def block_reason(self) -> str:
        return self._block_reason

    def load(self) -> VideoSubmissionSessionLoadResult:
        if not self.path.exists():
            return VideoSubmissionSessionLoadResult(None, "missing", source_path=str(self.path))
        try:
            raw = self.path.read_bytes()
        except OSError as error:
            return self._blocked("unreadable", str(error))
        primary, issue = self._decode(raw)
        if primary is not None:
            self._last_revision = int(primary["session_revision"])
            return VideoSubmissionSessionLoadResult(primary, "loaded", source_path=str(self.path))
        self._write_blocked = True
        self._block_reason = issue
        # A valid backup is useful for display/recovery, while the original bytes
        # remain untouched and automatic persistence stays blocked.
        try:
            backup_raw = self.backup_path.read_bytes()
        except OSError:
            backup_raw = b""
        backup, _backup_issue = self._decode(backup_raw) if backup_raw else (None, "")
        if backup is not None:
            self._last_revision = int(backup["session_revision"])
            return VideoSubmissionSessionLoadResult(
                backup,
                "recovered_backup",
                issue,
                source_path=str(self.backup_path),
            )
        return VideoSubmissionSessionLoadResult(None, issue, issue, str(self.path))

    def save(
        self,
        state: Mapping[str, object],
        *,
        revision: int,
    ) -> VideoSubmissionSessionSaveResult:
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            return VideoSubmissionSessionSaveResult(False, int(revision) if isinstance(revision, int) else -1, "invalid revision")
        revision = int(revision)
        if self._write_blocked:
            return VideoSubmissionSessionSaveResult(
                False, revision, self._block_reason or "session file requires recovery"
            )
        payload = dict(state)
        payload["version"] = SESSION_VERSION
        payload["session_revision"] = revision
        try:
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            return VideoSubmissionSessionSaveResult(False, revision, str(error))

        validated, validation_error = self._decode(encoded)
        if validated is None:
            return VideoSubmissionSessionSaveResult(False, revision, validation_error)
        if revision < self._last_revision:
            return VideoSubmissionSessionSaveResult(
                False, revision, f"stale revision {revision}; latest is {self._last_revision}"
            )

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                try:
                    previous = self.path.read_bytes()
                except OSError as error:
                    return VideoSubmissionSessionSaveResult(False, revision, str(error))
                previous_state, previous_issue = self._decode(previous)
                if previous_state is None:
                    self._write_blocked = True
                    self._block_reason = previous_issue
                    return VideoSubmissionSessionSaveResult(False, revision, previous_issue)
                previous_revision = int(previous_state["session_revision"])
                self._last_revision = max(self._last_revision, previous_revision)
                if revision < previous_revision:
                    return VideoSubmissionSessionSaveResult(
                        False,
                        revision,
                        f"stale revision {revision}; latest is {previous_revision}",
                    )
                self._atomic_write(self.backup_path, previous)
            self._atomic_write(self.path, encoded)
            self._last_revision = revision
            return VideoSubmissionSessionSaveResult(True, revision)
        except OSError as error:
            return VideoSubmissionSessionSaveResult(False, revision, str(error))

    def _blocked(self, status: str, detail: str) -> VideoSubmissionSessionLoadResult:
        self._write_blocked = True
        self._block_reason = detail or status
        return VideoSubmissionSessionLoadResult(None, status, detail, str(self.path))

    @staticmethod
    def _decode(raw: bytes) -> tuple[dict[str, object] | None, str]:
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return None, f"invalid_json: {error}"
        if not isinstance(decoded, dict):
            return None, "invalid_document: root must be an object"
        version = decoded.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SESSION_VERSION:
            try:
                numeric = int(version)
            except (TypeError, ValueError, OverflowError):
                numeric = -1
            if numeric > SESSION_VERSION:
                return None, f"future_version: {numeric}"
            return None, f"unsupported_version: {version!r}"
        root_fields = {
            "version", "session_revision", "active_record_id", "records",
            "source_subtitle_links",
        }
        if set(decoded) != root_fields:
            return None, "invalid_document: unknown or missing root fields"
        records = decoded.get("records")
        if not isinstance(records, list):
            return None, "invalid_document: records must be a list"
        issue = _validate_session(decoded)
        if issue:
            return None, f"invalid_document: {issue}"
        return decoded, ""

    @staticmethod
    def _atomic_write(target: Path, data: bytes) -> None:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        temporary = Path(temp_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            with writable_replace_target(target):
                os.replace(temporary, target)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


__all__ = [
    "SESSION_VERSION",
    "VideoSubmissionSessionLoadResult",
    "VideoSubmissionSessionSaveResult",
    "VideoSubmissionSessionStore",
]


class _InvalidSession(ValueError):
    pass


def _expect_map(value: object, fields: set[str], *, required: set[str] | None = None) -> Mapping[str, object]:
    if not isinstance(value, dict) or not (fields if required is None else required).issubset(value) or not set(value).issubset(fields):
        raise _InvalidSession("object fields do not match the supported schema")
    return value


def _expect_str(value: object, name: str, *, empty: bool = True) -> str:
    if not isinstance(value, str) or (not empty and not value):
        raise _InvalidSession(f"{name} must be a string")
    return value


def _expect_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise _InvalidSession(f"{name} must be a boolean")
    return value


def _expect_int(value: object, name: str, *, optional: bool = False) -> int | None:
    if optional and value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _InvalidSession(f"{name} must be an integer")
    return value


def _expect_str_list(value: object, name: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise _InvalidSession(f"{name} must be a list of strings")


def _validate_meta(value: object) -> None:
    fields = {"title", "tid", "tags", "copyright", "source", "desc", "dynamic", "cover_path", "dtime", "open_subtitle"}
    item = _expect_map(value, fields)
    for key in ("title", "source", "desc", "dynamic", "cover_path"):
        _expect_str(item[key], key)
    from media_source.embedded_metadata import _safe_archive_source
    if _safe_archive_source(item["source"]) != item["source"]:
        raise _InvalidSession("unsafe archive source URL")
    _expect_int(item["tid"], "tid")
    _expect_int(item["copyright"], "copyright")
    _expect_int(item["dtime"], "dtime", optional=True)
    _expect_bool(item["open_subtitle"], "open_subtitle")
    _expect_str_list(item["tags"], "tags")


def _validate_selection(value: object) -> None:
    item = _expect_map(value, {"video_path", "line", "threads", "subtitles"})
    _expect_str(item["video_path"], "video_path")
    if item["line"] is not None:
        _expect_str(item["line"], "line")
    _expect_int(item["threads"], "threads", optional=True)
    if not isinstance(item["subtitles"], list):
        raise _InvalidSession("subtitles must be a list")
    for track in item["subtitles"]:
        row = _expect_map(track, {"path", "lan"})
        _expect_str(row["path"], "subtitle path")
        _expect_str(row["lan"], "subtitle language")


def _validate_group(value: object, *, candidate: bool = False) -> None:
    fields = {"name", "tags", "is_default"} if not candidate else {"group_id", "name", "tags"}
    item = _expect_map(value, fields)
    _expect_str(item["name"], "tag group name")
    _expect_str_list(item["tags"], "tag group tags")
    if candidate:
        _expect_int(item["group_id"], "group_id")
    else:
        _expect_bool(item["is_default"], "is_default")


def _validate_form_snapshot(value: object) -> None:
    if value is None:
        return
    fields = {"meta", "selection", "subtitle_target_language", "subtitle_source_language", "seeded_subtitle_paths", "subtitle_list_manually_edited", "candidates", "selected_tag_group_index", "cover_path_manually_edited"}
    required = fields - {"cover_path_manually_edited"}
    item = _expect_map(value, fields, required=required)
    _validate_meta(item["meta"])
    _validate_selection(item["selection"])
    for key in ("subtitle_target_language", "subtitle_source_language"):
        _expect_str(item[key], key)
    _expect_str_list(item["seeded_subtitle_paths"], "seeded_subtitle_paths")
    _expect_bool(item["subtitle_list_manually_edited"], "subtitle_list_manually_edited")
    _expect_int(item["selected_tag_group_index"], "selected_tag_group_index")
    if "cover_path_manually_edited" in item:
        _expect_bool(item["cover_path_manually_edited"], "cover_path_manually_edited")
    candidates = _expect_map(item["candidates"], {"category_tid", "category_name", "category_state", "category_manually_edited", "tag_groups", "tags", "tag_state", "tags_manually_edited"})
    _expect_int(candidates["category_tid"], "category_tid", optional=True)
    _expect_str(candidates["category_name"], "category_name")
    for key in ("category_state", "tag_state"):
        state = _expect_str(candidates[key], key)
        if state not in {"idle", "success", "empty", "failed", "expired", "cancelled"}:
            raise _InvalidSession(f"unsupported {key}")
    for key in ("category_manually_edited", "tags_manually_edited"):
        _expect_bool(candidates[key], key)
    _expect_str_list(candidates["tags"], "candidate tags")
    groups = candidates["tag_groups"]
    if not isinstance(groups, list):
        raise _InvalidSession("candidate tag_groups must be a list")
    for group in groups:
        _validate_group(group)


def _validate_signature(value: object) -> None:
    if value is None:
        return
    if isinstance(value, list):
        for item in value:
            _validate_signature(item)
        return
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if value != value or value in {float("inf"), float("-inf")}:
            raise _InvalidSession("signature contains non-finite number")
        return
    raise _InvalidSession("recommendation signature contains unsupported value")


def _validate_recommendation_context(value: object) -> None:
    if value is None:
        return
    item = _expect_map(value, {"form", "states", "signatures"})
    form = _expect_map(item["form"], {"category_tid", "category_name", "category_state", "category_manually_edited", "tag_groups", "tags", "tag_state", "tags_manually_edited"})
    _expect_int(form["category_tid"], "category_tid", optional=True)
    _expect_str(form["category_name"], "category_name")
    for key in ("category_state", "tag_state"):
        state = _expect_str(form[key], key)
        if state not in {"idle", "success", "empty", "failed", "expired", "cancelled"}:
            raise _InvalidSession(f"unsupported {key}")
    for key in ("category_manually_edited", "tags_manually_edited"):
        _expect_bool(form[key], key)
    _expect_str_list(form["tags"], "recommended tags")
    if not isinstance(form["tag_groups"], list):
        raise _InvalidSession("tag_groups must be a list")
    for group in form["tag_groups"]:
        _validate_group(group)
    for field, allowed in (("states", {"idle", "success", "empty", "failed", "expired", "cancelled"}), ("signatures", None)):
        mapping = _expect_map(item[field], {"category", "tags"})
        for key in ("category", "tags"):
            value = mapping[key]
            if field == "states":
                if not isinstance(value, str) or value not in allowed:
                    raise _InvalidSession("unsupported recommendation state")
            else:
                _validate_signature(value)


def _validate_candidate(value: object) -> None:
    item = _expect_map(value, {"value", "status", "source", "input_signature", "revision"})
    status = _expect_str(item["status"], "candidate status")
    if status not in {"success", "empty", "failed", "expired", "cancelled"}:
        raise _InvalidSession("candidate status is not completed")
    _expect_str(item["source"], "candidate source")
    _expect_str(item["input_signature"], "candidate signature")
    _expect_int(item["revision"], "candidate revision")
    payload = _expect_map(item["value"], {"type", "result", "source", "groups", "tag_group_definitions"})
    if payload.get("type") != "combined":
        raise _InvalidSession("unsupported recommendation candidate type")
    result = _expect_map(payload["result"], {"translated_title", "tid", "group_ids", "tags"})
    _expect_str(result["translated_title"], "translated_title")
    _expect_int(result["tid"], "recommendation tid", optional=True)
    if not isinstance(result["group_ids"], list):
        raise _InvalidSession("group_ids must be a list")
    for group_id in result["group_ids"]:
        _expect_int(group_id, "group id")
    _expect_str_list(result["tags"], "recommended tags")
    source = _expect_map(payload["source"], {"title", "url", "translated_title", "uploader", "handle", "description"})
    for key, text in source.items():
        _expect_str(text, key)
    if source["url"] and not _validate_url(source["url"]):
        raise _InvalidSession("unsafe candidate source URL")
    for name in ("groups", "tag_group_definitions"):
        if not isinstance(payload[name], list):
            raise _InvalidSession(f"{name} must be a list")
        for group in payload[name]:
            _validate_group(group, candidate=name == "groups")


def _validate_url(value: str) -> bool:
    from media_source.embedded_metadata import _safe_source_url
    return isinstance(value, str) and bool(_safe_source_url(value))


def _validate_session(state: Mapping[str, object]) -> str:
    try:
        revision = state.get("session_revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise _InvalidSession("session_revision must be a non-negative integer")
        records = state.get("records")
        assert isinstance(records, list)
        record_fields = {"record_id", "metadata", "source", "archive_meta", "upload_selection", "draft_id", "task_id", "title_state", "description_state", "archive_source_manually_edited", "source_language", "target_language", "translated_title_language", "search_root", "manually_edited_selection_fields", "url_aliases", "path_aliases", "path_alias_indexed", "ui_state"}
        record_ids: list[str] = []
        for raw in records:
            item = _expect_map(raw, record_fields)
            record_id = _expect_str(item["record_id"], "record_id", empty=False)
            try:
                parsed_id = uuid.UUID(record_id)
            except (ValueError, AttributeError) as error:
                raise _InvalidSession("record_id must be a UUID") from error
            if parsed_id.version != 4:
                raise _InvalidSession("record_id must be a UUID4")
            if record_id in record_ids:
                raise _InvalidSession("duplicate record_id")
            record_ids.append(record_id)
            metadata = item["metadata"]
            if metadata is not None:
                meta = _expect_map(metadata, {"key", "title", "description", "source_url", "uploader", "handle", "media_path", "origin", "download_root"})
                for key, text in meta.items():
                    _expect_str(text, key)
                if meta["source_url"] and not _validate_url(meta["source_url"]):
                    raise _InvalidSession("unsafe metadata source URL")
                if meta["key"].startswith(("http://", "https://")) and not _validate_url(meta["key"]):
                    raise _InvalidSession("unsafe metadata key")
                if meta["media_path"].startswith(("http://", "https://")) or meta["download_root"].startswith(("http://", "https://")):
                    raise _InvalidSession("media paths must be local")
            source = _expect_map(item["source"], {"title", "url", "translated_title", "uploader", "handle", "description", "manually_edited_fields"})
            for key in ("title", "url", "translated_title", "uploader", "handle", "description"):
                _expect_str(source[key], key)
            if source["url"] and not _validate_url(source["url"]):
                raise _InvalidSession("unsafe source URL")
            _expect_str_list(source["manually_edited_fields"], "manually_edited_fields")
            if any(value not in {"title", "url", "translated_title", "uploader", "handle", "description"} for value in source["manually_edited_fields"]):
                raise _InvalidSession("unknown manually edited source field")
            _validate_meta(item["archive_meta"])
            _validate_selection(item["upload_selection"])
            for key in ("draft_id", "task_id"):
                if item[key] is not None:
                    _expect_str(item[key], key)
            for key in ("title_state", "description_state"):
                follow = _expect_map(item[key], {"following", "manual", "latest_derived"})
                _expect_bool(follow["following"], "following")
                _expect_bool(follow["manual"], "manual")
                _expect_str(follow["latest_derived"], "latest_derived")
            _expect_bool(item["archive_source_manually_edited"], "archive source edited")
            for key in ("source_language", "target_language", "translated_title_language", "search_root"):
                _expect_str(item[key], key)
            _expect_str_list(item["manually_edited_selection_fields"], "manually_edited_selection_fields")
            if any(value not in {"video_path", "line", "threads", "subtitles"} for value in item["manually_edited_selection_fields"]):
                raise _InvalidSession("unknown manually edited selection field")
            _expect_str_list(item["url_aliases"], "url_aliases")
            if any(not _validate_url(value) for value in item["url_aliases"]):
                raise _InvalidSession("unsafe URL alias")
            _expect_str_list(item["path_aliases"], "path_aliases")
            _expect_bool(item["path_alias_indexed"], "path_alias_indexed")
            ui = _expect_map(item["ui_state"], {"form_snapshot", "recommendation_context", "recommendation_candidates"})
            _validate_form_snapshot(ui["form_snapshot"])
            _validate_recommendation_context(ui["recommendation_context"])
            candidates = _expect_map(ui["recommendation_candidates"], {"combined"}, required=set())
            for candidate in candidates.values():
                _validate_candidate(candidate)
        active = state.get("active_record_id")
        if active is not None:
            _expect_str(active, "active_record_id", empty=False)
            if active not in record_ids:
                raise _InvalidSession("active_record_id is not in records")
        links = state.get("source_subtitle_links")
        if not isinstance(links, list):
            raise _InvalidSession("source_subtitle_links must be a list")
        link_fields = {"subtitle_path", "kind", "alias", "source", "submission_record_id", "active", "override"}
        for raw in links:
            link = _expect_map(raw, link_fields)
            for key in ("subtitle_path", "kind", "alias", "source", "submission_record_id"):
                _expect_str(link[key], key)
            if link["kind"] not in {"path", "url", "record"}:
                raise _InvalidSession("unknown subtitle link kind")
            if link["kind"] == "url" and not _validate_url(link["alias"]):
                raise _InvalidSession("unsafe subtitle source URL")
            if link["kind"] == "record" and link["alias"] not in record_ids:
                # Deleted source records remain as repairable links, so only check
                # format here rather than requiring a live record.
                try:
                    uuid.UUID(link["alias"])
                except ValueError as error:
                    raise _InvalidSession("record link alias must be a UUID") from error
            _expect_bool(link["active"], "link active")
            _expect_bool(link["override"], "link override")
        return ""
    except (_InvalidSession, AssertionError, TypeError, ValueError, OverflowError) as error:
        return str(error) or "invalid session schema"
