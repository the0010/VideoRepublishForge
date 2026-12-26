"""Explicit JSON codec for the GUI-owned parts of video form sessions."""

from __future__ import annotations

from media_source.embedded_metadata import _safe_archive_source

from collections.abc import Mapping
import math
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from core.bili_recommendations import TagGroupCandidate, VideoSubmissionRecommendation
from gui.components.bili_archive_form import (
    ArchiveFormSessionSnapshot,
    ArchiveRecommendationSnapshot,
)
from media_sink.models import ArchiveMeta, SubtitleTrack, UploadSelection
from subforge_app.tag_groups import TagGroup
from subforge_app.video_submission_session import RecommendationCandidate, SubmissionRecord


_COMPLETED = {"success", "empty", "failed", "expired", "cancelled"}


def _json_value(value: object, depth: int = 0) -> object:
    if depth > 12:
        raise ValueError("session value is nested too deeply")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite number is not supported")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_value(item, depth + 1) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _json_value(item, depth + 1) for key, item in value.items()}
    raise TypeError(f"unsupported session value: {type(value).__name__}")


def _safe_source_url(value: object) -> str:
    from media_source.embedded_metadata import _safe_source_url as sanitize
    return sanitize(value)


def _encode_signature(value: object) -> object:
    if not isinstance(value, tuple):
        raise TypeError("recommendation signature must be a tuple")

    def encode(item: object) -> object:
        if isinstance(item, (tuple, list)):
            return [encode(child) for child in item]
        if item is None or isinstance(item, (str, bool, int)):
            return item
        if isinstance(item, float) and math.isfinite(item):
            return item
        raise TypeError("unsupported recommendation signature field")

    return [encode(item) for item in value]


def _encode_tag_group(group: TagGroup) -> dict[str, object]:
    return {"name": group.name, "tags": list(group.tags), "is_default": group.is_default}


def _decode_tag_group(value: object) -> TagGroup:
    if not isinstance(value, Mapping):
        raise ValueError("tag group must be an object")
    tags = value.get("tags", ())
    return TagGroup(
        name=str(value.get("name", "") or ""),
        tags=tuple(str(tag) for tag in tags) if isinstance(tags, (list, tuple)) else (),
        is_default=bool(value.get("is_default", False)),
    )


def _encode_archive_meta(meta: ArchiveMeta) -> dict[str, object]:
    return {
        "title": meta.title,
        "tid": meta.tid,
        "tags": list(meta.tags),
        "copyright": meta.copyright,
        "source": _safe_archive_source(meta.source),
        "desc": meta.desc,
        "dynamic": meta.dynamic,
        "cover_path": meta.cover_path,
        "dtime": meta.dtime,
        "open_subtitle": meta.open_subtitle,
    }


def _decode_archive_meta(value: object) -> ArchiveMeta:
    if not isinstance(value, Mapping):
        raise ValueError("archive metadata must be an object")
    tags = value.get("tags", ())
    return ArchiveMeta(
        title=str(value.get("title", "") or ""),
        tid=int(value.get("tid", 0)),
        tags=tuple(str(tag) for tag in tags) if isinstance(tags, (list, tuple)) else (),
        copyright=int(value.get("copyright", 2)),
        source=str(value.get("source", "") or ""),
        desc=str(value.get("desc", "") or ""),
        dynamic=str(value.get("dynamic", "") or ""),
        cover_path=str(value.get("cover_path", "") or ""),
        dtime=int(value["dtime"]) if value.get("dtime") is not None else None,
        open_subtitle=bool(value.get("open_subtitle", False)),
    )


def _encode_selection(selection: UploadSelection) -> dict[str, object]:
    return {
        "video_path": selection.video_path,
        "line": selection.line,
        "threads": selection.threads,
        "subtitles": [{"path": row.path, "lan": row.lan} for row in selection.subtitles],
    }


def _decode_selection(value: object) -> UploadSelection:
    if not isinstance(value, Mapping):
        raise ValueError("upload selection must be an object")
    rows = value.get("subtitles", ())
    tracks = tuple(
        SubtitleTrack(str(row.get("path", "") or ""), str(row.get("lan", "") or ""))
        for row in rows
        if isinstance(row, Mapping)
    ) if isinstance(rows, (tuple, list)) else ()
    return UploadSelection(
        video_path=str(value.get("video_path", "") or ""),
        line=str(value["line"]) if value.get("line") is not None else None,
        threads=int(value["threads"]) if value.get("threads") is not None else None,
        subtitles=tracks,
    )


def encode_archive_form_snapshot(snapshot: object) -> dict[str, object] | None:
    if not isinstance(snapshot, ArchiveFormSessionSnapshot):
        return None
    candidates = snapshot.candidates
    return {
        "meta": _encode_archive_meta(snapshot.meta),
        "selection": _encode_selection(snapshot.selection),
        "subtitle_target_language": snapshot.subtitle_target_language,
        "subtitle_source_language": snapshot.subtitle_source_language,
        "seeded_subtitle_paths": list(snapshot.seeded_subtitle_paths),
        "subtitle_list_manually_edited": snapshot.subtitle_list_manually_edited,
        "candidates": {
            "category_tid": candidates.category_tid,
            "category_name": candidates.category_name,
            "category_state": candidates.category_state if candidates.category_state in _COMPLETED else "idle",
            "category_manually_edited": candidates.category_manually_edited,
            "tag_groups": [_encode_tag_group(group) for group in candidates.tag_groups],
            "tags": list(candidates.tags),
            "tag_state": candidates.tag_state if candidates.tag_state in _COMPLETED else "idle",
            "tags_manually_edited": candidates.tags_manually_edited,
        },
        "selected_tag_group_index": snapshot.selected_tag_group_index,
        "cover_path_manually_edited": snapshot.cover_path_manually_edited,
    }


def decode_archive_form_snapshot(value: object) -> ArchiveFormSessionSnapshot | None:
    if not isinstance(value, Mapping):
        return None
    raw_candidates = value.get("candidates", {})
    raw_candidates = raw_candidates if isinstance(raw_candidates, Mapping) else {}
    groups = raw_candidates.get("tag_groups", ())
    category_state = str(raw_candidates.get("category_state", "idle") or "idle")
    tag_state = str(raw_candidates.get("tag_state", "idle") or "idle")
    candidates = ArchiveRecommendationSnapshot(
        category_tid=(int(raw_candidates["category_tid"]) if raw_candidates.get("category_tid") is not None else None),
        category_name=str(raw_candidates.get("category_name", "") or ""),
        category_state=category_state if category_state in _COMPLETED or category_state == "idle" else "idle",
        category_manually_edited=bool(raw_candidates.get("category_manually_edited", False)),
        tag_groups=tuple(_decode_tag_group(group) for group in groups if isinstance(group, Mapping)) if isinstance(groups, (list, tuple)) else (),
        tags=tuple(str(tag) for tag in raw_candidates.get("tags", ()) if isinstance(tag, str)),
        tag_state=tag_state if tag_state in _COMPLETED or tag_state == "idle" else "idle",
        tags_manually_edited=bool(raw_candidates.get("tags_manually_edited", False)),
    )
    return ArchiveFormSessionSnapshot(
        meta=_decode_archive_meta(value.get("meta", {})),
        selection=_decode_selection(value.get("selection", {})),
        subtitle_target_language=str(value.get("subtitle_target_language", "") or ""),
        subtitle_source_language=str(value.get("subtitle_source_language", "") or ""),
        seeded_subtitle_paths=tuple(str(path) for path in value.get("seeded_subtitle_paths", ()) if isinstance(path, str)),
        subtitle_list_manually_edited=bool(value.get("subtitle_list_manually_edited", False)),
        candidates=candidates,
        selected_tag_group_index=int(value.get("selected_tag_group_index", -1)),
        cover_path_manually_edited=bool(
            value.get("cover_path_manually_edited", False)
        ),
    )


def encode_recommendation_context(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    raw_form = value.get("form")
    raw_states = value.get("states")
    raw_signatures = value.get("signatures")
    if not isinstance(raw_form, Mapping) or not isinstance(raw_states, Mapping) or not isinstance(raw_signatures, Mapping):
        return None
    groups = raw_form.get("tag_groups", ())
    form = {
        "category_tid": raw_form.get("category_tid"),
        "category_name": raw_form.get("category_name", "") if isinstance(raw_form.get("category_name", ""), str) else "",
        "category_state": raw_form.get("category_state", "idle") if raw_form.get("category_state") in _COMPLETED else "idle",
        "category_manually_edited": bool(raw_form.get("category_manually_edited", False)),
        "tag_groups": [_encode_tag_group(group) for group in groups if isinstance(group, TagGroup)] if isinstance(groups, (tuple, list)) else [],
        "tags": [str(tag) for tag in raw_form.get("tags", ()) if isinstance(tag, str)],
        "tag_state": raw_form.get("tag_state", "idle") if raw_form.get("tag_state") in _COMPLETED else "idle",
        "tags_manually_edited": bool(raw_form.get("tags_manually_edited", False)),
    }
    states: dict[str, str] = {}
    signatures: dict[str, object] = {}
    for kind in ("category", "tags"):
        state = str(raw_states.get(kind, "idle") or "idle")
        signature = raw_signatures.get(kind)
        if state not in _COMPLETED or signature is None:
            states[kind] = "idle"
            signatures[kind] = None
            continue
        states[kind] = state
        try:
            signatures[kind] = _encode_signature(signature)
        except (TypeError, ValueError):
            states[kind] = "idle"
            signatures[kind] = None
    return {"form": form, "states": states, "signatures": signatures}


def decode_recommendation_context(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    raw_form = value.get("form")
    if not isinstance(raw_form, Mapping):
        return None
    form = dict(raw_form)
    groups = raw_form.get("tag_groups", ())
    form["tag_groups"] = tuple(_decode_tag_group(group) for group in groups if isinstance(group, Mapping)) if isinstance(groups, (tuple, list)) else ()
    return {
        "form": form,
        "states": dict(value.get("states", {})) if isinstance(value.get("states"), Mapping) else {},
        "signatures": {
            key: _restore_tuple(item)
            for key, item in value.get("signatures", {}).items()
        } if isinstance(value.get("signatures"), Mapping) else {},
    }


def _restore_tuple(value: object) -> object:
    if isinstance(value, list):
        return tuple(_restore_tuple(item) for item in value)
    if isinstance(value, Mapping):
        return {str(key): _restore_tuple(item) for key, item in value.items()}
    return value


def _encode_candidate_value(kind: str, value: object) -> object:
    if kind == "combined" and isinstance(value, Mapping):
        if set(value) != {"result", "source", "groups", "tag_group_definitions"}:
            return None
        result = value.get("result")
        if not isinstance(result, VideoSubmissionRecommendation):
            return None
        raw_source = value.get("source")
        if not isinstance(raw_source, Mapping) or set(raw_source) != {
            "title", "url", "translated_title", "uploader", "handle", "description"
        }:
            return None
        if any(not isinstance(item, str) for item in raw_source.values()):
            return None
        source = {key: raw_source[key] for key in (
            "title", "url", "translated_title", "uploader", "handle", "description"
        )}
        source["url"] = _safe_source_url(source["url"])
        groups = value.get("groups", ())
        definitions = value.get("tag_group_definitions", ())
        if not isinstance(groups, (tuple, list)) or any(not isinstance(item, TagGroupCandidate) for item in groups):
            return None
        if not isinstance(definitions, (tuple, list)) or any(not isinstance(item, TagGroup) for item in definitions):
            return None
        return {
            "type": "combined",
            "result": {
                "translated_title": result.translated_title,
                "tid": result.tid,
                "group_ids": list(result.group_ids),
                "tags": list(result.tags),
            },
            "source": source,
            "groups": [
                {"group_id": item.group_id, "name": item.name, "tags": list(item.tags)}
                for item in groups
            ],
            "tag_group_definitions": [
                _encode_tag_group(item) for item in definitions
            ],
        }
    return None


def _decode_candidate_value(value: object) -> object | None:
    if not isinstance(value, Mapping):
        return None
    if value.get("type") == "plain":
        return value.get("value")
    if value.get("type") != "combined":
        return None
    raw_result = value.get("result")
    if not isinstance(raw_result, Mapping):
        return None
    result = VideoSubmissionRecommendation(
        translated_title=str(raw_result.get("translated_title", "") or ""),
        tid=int(raw_result["tid"]) if raw_result.get("tid") is not None else None,
        group_ids=tuple(int(item) for item in raw_result.get("group_ids", ())),
        tags=tuple(str(item) for item in raw_result.get("tags", ())),
    )
    groups = value.get("groups", ())
    definitions = value.get("tag_group_definitions", ())
    return {
        "result": result,
        "source": dict(value.get("source", {})) if isinstance(value.get("source"), Mapping) else {},
        "groups": tuple(
            TagGroupCandidate(
                int(item.get("group_id", 0)),
                str(item.get("name", "") or ""),
                tuple(str(tag) for tag in item.get("tags", ())),
            )
            for item in groups if isinstance(item, Mapping)
        ) if isinstance(groups, (list, tuple)) else (),
        "tag_group_definitions": tuple(
            _decode_tag_group(item) for item in definitions if isinstance(item, Mapping)
        ) if isinstance(definitions, (list, tuple)) else (),
    }


def encode_recommendation_candidates(
    candidates: Mapping[str, RecommendationCandidate],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, candidate in candidates.items():
        if not isinstance(candidate, RecommendationCandidate):
            continue
        try:
            payload = _encode_candidate_value(str(key), candidate.value)
        except (TypeError, ValueError):
            continue
        if payload is None:
            continue
        status = candidate.status if candidate.status in _COMPLETED else "expired"
        result[str(key)] = {
            "value": payload,
            "status": status,
            "source": candidate.source,
            "input_signature": candidate.input_signature,
            "revision": int(candidate.revision),
        }
    return result


def decode_recommendation_candidates(value: object) -> dict[str, RecommendationCandidate]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, RecommendationCandidate] = {}
    for key, raw in value.items():
        if not isinstance(raw, Mapping):
            continue
        decoded = _decode_candidate_value(raw.get("value"))
        if decoded is None:
            continue
        status = str(raw.get("status", "expired") or "expired")
        result[str(key)] = RecommendationCandidate(
            kind=str(key),
            value=decoded,
            status=status if status in _COMPLETED else "expired",
            source=str(raw.get("source", "") or ""),
            input_signature=str(raw.get("input_signature", "") or ""),
            revision=int(raw.get("revision", 0)),
        )
    return result


def encode_record_ui_state(record: SubmissionRecord) -> dict[str, object]:
    return {
        "form_snapshot": encode_archive_form_snapshot(record.form_snapshot),
        "recommendation_context": encode_recommendation_context(record.recommendation_context),
        "recommendation_candidates": encode_recommendation_candidates(record.recommendation_candidates),
    }


def decode_record_ui_state(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {"form_snapshot": None, "recommendation_context": None, "recommendation_candidates": {}}
    return {
        "form_snapshot": decode_archive_form_snapshot(value.get("form_snapshot")),
        "recommendation_context": decode_recommendation_context(value.get("recommendation_context")),
        "recommendation_candidates": decode_recommendation_candidates(value.get("recommendation_candidates")),
    }


__all__ = [
    "decode_archive_form_snapshot",
    "decode_record_ui_state",
    "decode_recommendation_candidates",
    "decode_recommendation_context",
    "encode_archive_form_snapshot",
    "encode_record_ui_state",
    "encode_recommendation_candidates",
    "encode_recommendation_context",
]
