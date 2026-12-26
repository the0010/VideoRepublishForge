"""Versioned, credential-free subtitle translation session models and codecs."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Sequence

SESSION_VERSION = 1
DOCUMENT_VERSION = 1
_DOCUMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ORIGINS = frozenset({"manual", "online_subtitle", "whisper", "restored"})
_VIDEO_LINK_STATES = frozenset(
    {"pending", "linked", "not_found", "ambiguous", "probe_failed", "out_of_scope"}
)
_EXPORT_STATES = frozenset({"none", "pending", "writing", "succeeded", "failed", "unknown"})
_OPERATION_ACTIONS = frozenset({"translate", "continue", "retranslate", "selected_retranslate"})
_OPERATION_STATES = frozenset(
    {"queued", "preparing", "running", "stop_requested", "draining", "paused", "incomplete", "failed", "completed", "save_failed"}
)
_FORBIDDEN_KEYS = frozenset(
    {
        "api_key",
        "provider_api_keys",
        "backup_api_key",
        "backup_provider_api_keys",
        "github_token",
        "cookie",
        "cookies",
        "authorization",
        "headers",
        "api_config",
        "client",
        "http_response",
        "raw_response",
        "command",
        "executable",
    }
)


class SessionCodecError(ValueError):
    """A persisted session is malformed or contains fields outside its schema."""


class UnsupportedSessionVersion(SessionCodecError):
    """The file was written by a newer session codec and must stay untouched."""


class UnsafeSessionData(SessionCodecError):
    """The session payload contains credentials or executable runtime data."""


class DocumentStatus(str, Enum):
    IDLE = "idle"
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    STOP_REQUESTED = "stop_requested"
    DRAINING = "draining"
    PAUSED = "paused"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    COMPLETED = "completed"
    HIDDEN = "hidden"
    SAVE_FAILED = "save_failed"
    SOURCE_MISSING = "source_missing"
    SOURCE_CHANGED = "source_changed"


@dataclass(frozen=True)
class PersistentOperationBinding:
    document_id: str
    operation_id: str
    generation: int
    run_id: str
    document_revision: int

    def __post_init__(self) -> None:
        validate_document_id(self.document_id)
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise SessionCodecError("operation_id must be a non-empty string")
        if not isinstance(self.run_id, str) or not self.run_id:
            raise SessionCodecError("run_id must be a non-empty string")
        _require_int(self.generation, "generation", minimum=1)
        _require_int(self.document_revision, "document_revision", minimum=0)


@dataclass(frozen=True)
class TranslationDocumentView:
    document_id: str
    path: str
    name: str
    origin: str
    status: str = DocumentStatus.IDLE.value
    translated_count: int = 0
    total_count: int = 0
    untranslated_count: int = 0
    saved_count: int = 0
    last_error: str = ""
    source_video_path: str = ""
    submission_record_id: str = ""
    video_link_state: str = "pending"
    visible: bool = True
    updated_at: float = 0.0
    document_revision: int = 0
    source_conflict: bool = False
    source_missing: bool = False
    source_changed: bool = False
    operation_pending: bool = False
    pending_operation_summary: str = ""
    persistent: bool = True
    target_ids: tuple[int, ...] = ()
    selected_ids: Optional[tuple[int, ...]] = None
    whole_document: bool = False
    export_status: str = "none"
    export_paths: tuple[str, ...] = ()
    export_error: str = ""
    source_check_token: str = ""

    def __post_init__(self) -> None:
        validate_document_id(self.document_id)


@dataclass(frozen=True)
class SessionRestoreResult:
    active_document_id: Optional[str] = None
    document_ids: tuple[str, ...] = ()
    hidden_document_ids: tuple[str, ...] = ()
    orphan_document_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    catalog_revision: int = 0
    enabled: bool = True


def validate_document_id(value: Any) -> str:
    if not isinstance(value, str) or not _DOCUMENT_ID_RE.fullmatch(value):
        raise SessionCodecError("document_id must be a 32-character lowercase UUID")
    return value


def new_document_id() -> str:
    import uuid

    return uuid.uuid4().hex


def timeline_digest(cues: Sequence[Mapping[str, Any]]) -> str:
    """Hash cue identity, time axis, and both source-text layers."""
    digest = hashlib.sha256()
    for cue in cues:
        parts = (
            str(cue.get("id", "")),
            str(cue.get("start", "")),
            str(cue.get("end", "")),
            str(cue.get("baseline_text", "")),
            str(cue.get("processed_text", "")),
        )
        digest.update("\x1f".join(parts).encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def encode_catalog(value: Mapping[str, Any]) -> dict[str, Any]:
    _require_mapping(value, "catalog")
    _reject_unknown(value, _CATALOG_KEYS, "catalog")
    revision = _require_int(value.get("catalog_revision", 0), "catalog_revision", minimum=0)
    active = value.get("active_document_id")
    if active is not None:
        validate_document_id(active)
    raw_documents = value.get("documents", ())
    if not isinstance(raw_documents, (list, tuple)):
        raise SessionCodecError("catalog.documents must be a list")
    documents = [encode_catalog_entry(item) for item in raw_documents]
    ids = [item["document_id"] for item in documents]
    if len(ids) != len(set(ids)):
        raise SessionCodecError("catalog contains duplicate document IDs")
    if active is not None and active not in ids:
        active = None
    raw_tombstones = value.get("tombstones", ())
    if not isinstance(raw_tombstones, (list, tuple)):
        raise SessionCodecError("catalog.tombstones must be a list")
    tombstones = [encode_tombstone(item) for item in raw_tombstones]
    return {
        "version": SESSION_VERSION,
        "catalog_revision": revision,
        "active_document_id": active,
        "documents": documents,
        "tombstones": tombstones,
    }


def decode_catalog(value: Any) -> dict[str, Any]:
    _require_mapping(value, "catalog")
    version = _require_int(value.get("version"), "catalog.version", minimum=1)
    if version > SESSION_VERSION:
        raise UnsupportedSessionVersion(f"unsupported catalog version {version}")
    if version != SESSION_VERSION:
        raise SessionCodecError(f"unsupported catalog version {version}")
    return encode_catalog(value)


def encode_catalog_entry(value: Any) -> dict[str, Any]:
    _require_mapping(value, "catalog entry")
    _reject_unknown(value, _CATALOG_ENTRY_KEYS, "catalog entry")
    document_id = validate_document_id(value.get("document_id"))
    origin = _string(value.get("origin", "manual"), "origin")
    if origin not in _ORIGINS:
        raise SessionCodecError(f"unsupported origin {origin!r}")
    status = _string(value.get("status", DocumentStatus.IDLE.value), "status")
    if status not in {item.value for item in DocumentStatus}:
        raise SessionCodecError(f"unsupported document status {status!r}")
    video_link_state = _string(value.get("video_link_state", "pending"), "video_link_state")
    if video_link_state not in _VIDEO_LINK_STATES:
        raise SessionCodecError(f"unsupported video link state {video_link_state!r}")
    counts = {}
    for key in ("translated_count", "total_count", "untranslated_count", "saved_count"):
        counts[key] = _require_int(value.get(key, 0), key, minimum=0)
    if counts["translated_count"] > counts["total_count"] or counts["untranslated_count"] > counts["total_count"]:
        raise SessionCodecError("catalog counts exceed total_count")
    entry = {
        "document_id": document_id,
        "name": _string(value.get("name", ""), "name"),
        "source_path": _string(value.get("source_path", ""), "source_path"),
        "origin": origin,
        "visible": _require_bool(value.get("visible", True), "visible"),
        "updated_at": _require_number(value.get("updated_at", 0.0), "updated_at"),
        "status": status,
        **counts,
        "last_error": _string(value.get("last_error", ""), "last_error"),
        "document_revision": _require_int(value.get("document_revision", 0), "document_revision", minimum=0),
        "source_sha256": _digest_or_empty(value.get("source_sha256", ""), "source_sha256"),
        "timeline_digest": _digest_or_empty(value.get("timeline_digest", ""), "timeline_digest"),
        "source_conflict": _require_bool(value.get("source_conflict", False), "source_conflict"),
        "source_missing": _require_bool(value.get("source_missing", False), "source_missing"),
        "source_changed": _require_bool(value.get("source_changed", False), "source_changed"),
        "operation_pending": _require_bool(value.get("operation_pending", False), "operation_pending"),
        "pending_operation_summary": _string(value.get("pending_operation_summary", ""), "pending_operation_summary"),
        "source_video_path": _string(value.get("source_video_path", ""), "source_video_path"),
        "submission_record_id": _string(value.get("submission_record_id", ""), "submission_record_id"),
        "video_link_state": video_link_state,
    }
    return entry


def encode_tombstone(value: Any) -> dict[str, Any]:
    _require_mapping(value, "tombstone")
    _reject_unknown(value, _TOMBSTONE_KEYS, "tombstone")
    return {
        "document_id": validate_document_id(value.get("document_id")),
        "deletion_revision": _require_int(value.get("deletion_revision"), "deletion_revision", minimum=1),
        "deleted_at": _require_number(value.get("deleted_at", time.time()), "deleted_at"),
    }


def encode_document(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one complete document checkpoint."""
    _require_mapping(value, "document")
    _reject_unknown(value, _DOCUMENT_KEYS, "document")
    version = _require_int(value.get("version", DOCUMENT_VERSION), "document.version", minimum=1)
    if version > DOCUMENT_VERSION:
        raise UnsupportedSessionVersion(f"unsupported document version {version}")
    if version != DOCUMENT_VERSION:
        raise SessionCodecError(f"unsupported document version {version}")

    source = _encode_source(value.get("source", {}))
    subtitles = _encode_subtitles(value.get("subtitles", {}))
    translations = _encode_translations(value.get("translations", {}))
    operation = _encode_operation(value.get("operation", {}))
    export_state = _encode_export_state(value.get("export_state", {}))
    media_refs = _encode_media_refs(value.get("media_refs", {}))
    document_id = validate_document_id(value.get("document_id"))
    write_sequence = _require_int(value.get("write_sequence", 0), "write_sequence", minimum=0)
    if document_id != source["document_id"]:
        raise SessionCodecError("source.document_id does not match document.document_id")
    cue_ids = {cue["id"] for cue in subtitles["cues"]}
    for mapping_name in ("raw", "display"):
        unknown = set(map(int, translations[mapping_name])) - cue_ids
        if unknown:
            raise SessionCodecError(
                f"translations.{mapping_name} references unknown IDs: {sorted(unknown)}"
            )
    operation_ids = set(operation["target_ids"])
    plan_ids = [item for batch in operation["batch_plan"] for item in batch]
    if not set(plan_ids).issubset(operation_ids):
        raise SessionCodecError("batch plan references IDs outside operation targets")
    if len(plan_ids) != len(set(plan_ids)):
        raise SessionCodecError("batch plan repeats operation target IDs")
    if any(index >= len(operation["batch_plan"]) for index in operation["completed_batches"]):
        raise SessionCodecError("completed batch index is outside the batch plan")
    if operation["selected_ids"] is not None:
        operation_ids.update(operation["selected_ids"])
    if operation["partial_success"]:
        operation_ids.update(map(int, operation["partial_success"]))
    if not operation_ids.issubset(cue_ids):
        raise SessionCodecError("operation target IDs must belong to the document")
    if not set(operation["failed_ids"]).issubset(cue_ids) or not set(operation["missing_ids"]).issubset(cue_ids):
        raise SessionCodecError("operation failed/missing IDs must belong to the document")
    if not set(map(int, operation["per_id_sequence"])).issubset(cue_ids):
        raise SessionCodecError("operation sequence IDs must belong to the document")
    if any(sequence > write_sequence for sequence in operation["per_id_sequence"].values()):
        raise SessionCodecError("per-ID sequence exceeds document write_sequence")
    progress = operation["progress_state"]
    progress_ids = set(map(int, progress["per_id_sequence"]))
    for record in progress["batches"].values():
        progress_ids.update(map(int, record["translations"]))
        progress_ids.update(record["target_ids"])
    if not progress_ids.issubset(cue_ids):
        raise SessionCodecError("progress state references IDs outside the document")
    if progress["sequence"] > write_sequence:
        raise SessionCodecError("progress sequence exceeds document write_sequence")
    if source["timeline_digest"] and source["timeline_digest"] != subtitles["timeline_digest"]:
        raise SessionCodecError("source timeline digest does not match subtitle structure")
    return {
        "version": DOCUMENT_VERSION,
        "document_id": document_id,
        "document_revision": _require_int(value.get("document_revision", 0), "document_revision", minimum=0),
        "write_sequence": write_sequence,
        "created_at": _require_number(value.get("created_at", time.time()), "created_at"),
        "updated_at": _require_number(value.get("updated_at", time.time()), "updated_at"),
        "source": source,
        "subtitles": subtitles,
        "translations": translations,
        "operation": operation,
        "export_state": export_state,
        "media_refs": media_refs,
    }


def decode_document(value: Any) -> dict[str, Any]:
    _require_mapping(value, "document")
    version = _require_int(value.get("version"), "document.version", minimum=1)
    if version > DOCUMENT_VERSION:
        raise UnsupportedSessionVersion(f"unsupported document version {version}")
    if version != DOCUMENT_VERSION:
        raise SessionCodecError(f"unsupported document version {version}")
    return encode_document(value)


def _encode_source(value: Any) -> dict[str, Any]:
    _require_mapping(value, "source")
    _reject_unknown(value, _SOURCE_KEYS, "source")
    origin = _string(value.get("origin", "manual"), "source.origin")
    if origin not in _ORIGINS:
        raise SessionCodecError(f"unsupported source origin {origin!r}")
    aliases = value.get("path_aliases", ())
    if not isinstance(aliases, (list, tuple)) or any(not isinstance(x, str) for x in aliases):
        raise SessionCodecError("source.path_aliases must be a list of strings")
    source_size = value.get("size")
    mtime_ns = value.get("mtime_ns")
    return {
        "document_id": validate_document_id(value.get("document_id")),
        "source_path": _string(value.get("source_path", ""), "source.source_path"),
        "size": None if source_size is None else _require_int(source_size, "source.size", minimum=0),
        "mtime_ns": None if mtime_ns is None else _require_int(mtime_ns, "source.mtime_ns", minimum=0),
        "sha256": _digest_or_empty(value.get("sha256", ""), "source.sha256"),
        "path_aliases": list(dict.fromkeys(aliases)),
        "origin": origin,
        "timeline_digest": _digest_or_empty(value.get("timeline_digest", ""), "source.timeline_digest"),
        "source_missing": _require_bool(value.get("source_missing", False), "source.source_missing"),
        "source_changed": _require_bool(value.get("source_changed", False), "source.source_changed"),
        "source_conflict": _require_bool(value.get("source_conflict", False), "source.source_conflict"),
    }


def _encode_subtitles(value: Any) -> dict[str, Any]:
    _require_mapping(value, "subtitles")
    _reject_unknown(value, _SUBTITLE_KEYS, "subtitles")
    raw_cues = value.get("cues", ())
    if not isinstance(raw_cues, (list, tuple)):
        raise SessionCodecError("subtitles.cues must be a list")
    cues = []
    seen: set[int] = set()
    for raw in raw_cues:
        _require_mapping(raw, "subtitle cue")
        _reject_unknown(raw, _CUE_KEYS, "subtitle cue")
        cue_id = _require_int(raw.get("id"), "subtitle cue id", minimum=1)
        if cue_id in seen:
            raise SessionCodecError("subtitle IDs must be unique")
        seen.add(cue_id)
        cue = {
            "id": cue_id,
            "start": _string(raw.get("start"), "subtitle.start"),
            "end": _string(raw.get("end"), "subtitle.end"),
            "baseline_text": _string(raw.get("baseline_text"), "subtitle.baseline_text"),
            "processed_text": _string(raw.get("processed_text"), "subtitle.processed_text"),
        }
        if not _valid_timestamp(cue["start"]) or not _valid_timestamp(cue["end"]):
            raise SessionCodecError("subtitle cue contains an invalid timestamp")
        cues.append(cue)
    diagnostics = value.get("diagnostics", ())
    if not isinstance(diagnostics, (list, tuple)):
        raise SessionCodecError("subtitles.diagnostics must be a list")
    clean_diagnostics = []
    for item in diagnostics:
        _require_mapping(item, "diagnostic")
        _reject_unknown(item, _DIAGNOSTIC_KEYS, "diagnostic")
        clean_diagnostics.append(
            {
                "block_index": _require_int(item.get("block_index"), "diagnostic.block_index", minimum=0),
                "reason": _string(item.get("reason"), "diagnostic.reason"),
                "detail": _string(item.get("detail"), "diagnostic.detail"),
            }
        )
    digest = timeline_digest(cues)
    supplied = value.get("timeline_digest")
    if supplied and _digest_or_empty(supplied, "subtitles.timeline_digest") != digest:
        raise SessionCodecError("timeline digest does not match cue structure")
    return {
        "cues": cues,
        "structure_edited": _require_bool(value.get("structure_edited", False), "structure_edited"),
        "applied_rules_identity": _digest_or_empty(value.get("applied_rules_identity", ""), "applied_rules_identity"),
        "diagnostics": clean_diagnostics,
        "timeline_digest": digest,
    }


def _encode_translations(value: Any) -> dict[str, Any]:
    _require_mapping(value, "translations")
    _reject_unknown(value, _TRANSLATION_KEYS, "translations")
    cue_ids = set()
    raw_ids = set()
    raw = _translation_map(value.get("raw", {}), "translations.raw", raw_ids)
    display = _translation_map(value.get("display", {}), "translations.display", cue_ids)
    fingerprints = value.get("config_fingerprints", ())
    if not isinstance(fingerprints, (list, tuple)):
        raise SessionCodecError("config_fingerprints must be a list")
    clean_fingerprints = [_digest_or_empty(item, "config_fingerprint") for item in fingerprints]
    if any(not item for item in clean_fingerprints):
        raise SessionCodecError("config_fingerprints cannot contain empty values")
    return {
        "raw": raw,
        "display": display,
        "translation_fingerprint": _digest_or_empty(value.get("translation_fingerprint", ""), "translation_fingerprint"),
        "config_fingerprints": list(dict.fromkeys(clean_fingerprints)),
        "mixed_source": _require_bool(value.get("mixed_source", False), "mixed_source"),
        "source_lang": _string(value.get("source_lang", ""), "source_lang"),
        "target_lang": _string(value.get("target_lang", ""), "target_lang"),
        "provider": _string(value.get("provider", ""), "provider"),
        "model": _string(value.get("model", ""), "model"),
    }


def _encode_operation(value: Any) -> dict[str, Any]:
    _require_mapping(value, "operation")
    _reject_unknown(value, _OPERATION_KEYS, "operation")
    operation_id = value.get("operation_id", "")
    generation = _require_int(value.get("generation", 0), "operation.generation", minimum=0)
    action = value.get("action", "")
    if not isinstance(action, str) or (action and action not in _OPERATION_ACTIONS):
        raise SessionCodecError(f"unsupported operation action {action!r}")
    state = value.get("state", "")
    if not isinstance(state, str) or (state and state not in _OPERATION_STATES):
        raise SessionCodecError(f"unsupported operation state {state!r}")
    target_ids = _id_list(value.get("target_ids", ()), "operation.target_ids")
    selected_ids = value.get("selected_ids")
    if selected_ids is not None:
        selected_ids = _id_list(selected_ids, "operation.selected_ids")
    per_id = value.get("per_id_sequence", {})
    _require_mapping(per_id, "operation.per_id_sequence")
    clean_per_id: dict[str, int] = {}
    for key, sequence in per_id.items():
        if not isinstance(key, str) or not key.isdigit() or str(int(key)) != key or int(key) <= 0:
            raise SessionCodecError("operation.per_id_sequence keys must be canonical IDs")
        cue_id = _require_int(int(key), "operation.per_id_sequence key", minimum=1)
        clean_per_id[str(cue_id)] = _require_int(sequence, "operation.per_id_sequence value", minimum=0)
    return {
        "operation_id": _string(operation_id, "operation.operation_id"),
        "generation": generation,
        "action": _string(action, "operation.action"),
        "state": _string(state, "operation.state"),
        "target_ids": target_ids,
        "selected_ids": selected_ids,
        "whole_document": _require_bool(value.get("whole_document", False), "operation.whole_document"),
        "input_digest": _digest_or_empty(value.get("input_digest", ""), "operation.input_digest"),
        "progress_contract_version": _require_int(value.get("progress_contract_version", 0), "operation.progress_contract_version", minimum=0),
        "contract": _digest_or_empty(value.get("contract", ""), "operation.contract"),
        "batch_plan": _id_batches(value.get("batch_plan", ())),
        "completed_batches": _int_list(value.get("completed_batches", ()), "operation.completed_batches"),
        "partial_success": _translation_map(value.get("partial_success", {}), "operation.partial_success"),
        "per_id_sequence": clean_per_id,
        "failed_ids": _id_list(value.get("failed_ids", ()), "operation.failed_ids"),
        "missing_ids": _id_list(value.get("missing_ids", ()), "operation.missing_ids"),
        "pause_reason": _string(value.get("pause_reason", ""), "operation.pause_reason"),
        "last_error": _string(value.get("last_error", ""), "operation.last_error"),
        "pending_summary": _string(value.get("pending_summary", ""), "operation.pending_summary"),
        "progress_state": _encode_progress_state(value.get("progress_state", {})),
    }


def _encode_export_state(value: Any) -> dict[str, Any]:
    _require_mapping(value, "export_state")
    _reject_unknown(value, _EXPORT_KEYS, "export_state")
    status = _string(value.get("status", "none"), "export_state.status")
    if status not in _EXPORT_STATES:
        raise SessionCodecError(f"unsupported export status {status!r}")
    paths = value.get("committed_paths", ())
    if not isinstance(paths, (list, tuple)) or any(not isinstance(item, str) for item in paths):
        raise SessionCodecError("export_state.committed_paths must be strings")
    policy = value.get("output_policy", {})
    _require_mapping(policy, "export_state.output_policy")
    _reject_unknown(policy, _OUTPUT_POLICY_KEYS, "export policy")
    clean_policy = {
        "auto_export": _require_bool(policy.get("auto_export", False), "output_policy.auto_export"),
        "package_export": _require_bool(policy.get("package_export", False), "output_policy.package_export"),
        "output_dir": _string(policy.get("output_dir", ""), "output_policy.output_dir"),
        "filename_mode": _string(policy.get("filename_mode", "original"), "output_policy.filename_mode"),
    }
    if clean_policy["filename_mode"] not in {"original", "translated", "both"}:
        raise SessionCodecError("output_policy.filename_mode is unsupported")
    return {
        "status": status,
        "committed_paths": list(paths),
        "output_policy": clean_policy,
        "error_summary": _string(value.get("error_summary", ""), "export_state.error_summary"),
    }


def _encode_progress_state(value: Any) -> dict[str, Any]:
    _require_mapping(value, "operation.progress_state")
    _reject_unknown(
        value,
        frozenset({"version", "contract", "sequence", "per_id_sequence", "batches"}),
        "progress state",
    )
    version = _require_int(value.get("version", 1), "progress.version", minimum=1)
    if version > 1:
        raise UnsupportedSessionVersion(f"unsupported progress version {version}")
    if version != 1:
        raise SessionCodecError(f"unsupported progress version {version}")
    sequence = _require_int(value.get("sequence", 0), "progress.sequence", minimum=0)
    contract = value.get("contract")
    if contract is not None:
        contract = _string(contract, "progress.contract")
        if contract:
            contract = _digest_or_empty(contract, "progress.contract")
    raw_id_sequence = value.get("per_id_sequence", {})
    _require_mapping(raw_id_sequence, "progress.per_id_sequence")
    id_sequence = _canonical_sequence_map(raw_id_sequence, sequence, "progress.per_id_sequence")
    raw_batches = value.get("batches", {})
    _require_mapping(raw_batches, "progress.batches")
    batches: dict[str, Any] = {}
    canonical_keys: set[str] = set()
    for raw_key, record in raw_batches.items():
        if not isinstance(raw_key, str) or not raw_key.isdigit() or str(int(raw_key)) != raw_key:
            raise SessionCodecError("progress batch indices must be canonical non-negative integers")
        if raw_key in canonical_keys:
            raise SessionCodecError("duplicate canonical progress batch index")
        canonical_keys.add(raw_key)
        _require_mapping(record, "progress batch")
        _reject_unknown(record, _PROGRESS_BATCH_KEYS, "progress batch")
        batch_sequence = _require_int(record.get("sequence", 0), "progress batch.sequence", minimum=0)
        if batch_sequence > sequence:
            raise SessionCodecError("batch sequence exceeds global progress sequence")
        translations = _translation_map(record.get("translations", {}), "progress batch.translations")
        targets = _id_list(record.get("target_ids", ()), "progress batch.target_ids")
        completed = _require_bool(record.get("completed", False), "progress batch.completed")
        per_id = _canonical_sequence_map(
            record.get("per_id_sequence", {}), batch_sequence, "progress batch.per_id_sequence"
        )
        if not set(per_id).issubset(set(translations)):
            raise SessionCodecError("batch per-ID sequence must refer to a stored translation")
        completed = completed and all(
            _is_real_translation(translations.get(str(target))) for target in targets
        )
        batches[raw_key] = {
            "translations": translations,
            "sequence": batch_sequence,
            "target_ids": targets,
            "completed": completed,
            "per_id_sequence": per_id,
        }
    return {
        "version": version,
        "contract": contract,
        "sequence": sequence,
        "per_id_sequence": id_sequence,
        "batches": batches,
    }


def _encode_media_refs(value: Any) -> dict[str, Any]:
    _require_mapping(value, "media_refs")
    _reject_unknown(value, _MEDIA_KEYS, "media_refs")
    size = value.get("last_media_size")
    mtime_ns = value.get("last_media_mtime_ns")
    state = _string(value.get("video_link_state", "pending"), "video_link_state")
    if state not in _VIDEO_LINK_STATES:
        raise SessionCodecError(f"unsupported video link state {state!r}")
    return {
        "source_video_path": _string(value.get("source_video_path", ""), "source_video_path"),
        "submission_record_id": _string(value.get("submission_record_id", ""), "submission_record_id"),
        "video_link_state": state,
        "last_media_size": None if size is None else _require_int(size, "last_media_size", minimum=0),
        "last_media_mtime_ns": None if mtime_ns is None else _require_int(mtime_ns, "last_media_mtime_ns", minimum=0),
    }


def _translation_map(value: Any, field_name: str, ids: Optional[set[int]] = None) -> dict[str, str]:
    _require_mapping(value, field_name)
    clean: dict[str, str] = {}
    for key, text in value.items():
        try:
            cue_id = _require_int(int(key), f"{field_name} key", minimum=1)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SessionCodecError(f"{field_name} keys must be positive integer IDs") from exc
        if str(cue_id) != str(key):
            raise SessionCodecError(f"{field_name} keys must use canonical decimal IDs")
        if ids is not None and cue_id in ids:
            raise SessionCodecError(f"{field_name} has duplicate ID {cue_id}")
        if ids is not None:
            ids.add(cue_id)
        clean[str(cue_id)] = _string(text, f"{field_name}[{cue_id}]")
    return clean


def _canonical_sequence_map(value: Any, maximum: int, field_name: str) -> dict[str, int]:
    _require_mapping(value, field_name)
    clean: dict[str, int] = {}
    for key, sequence in value.items():
        if not isinstance(key, str) or not key.isdigit() or str(int(key)) != key or int(key) <= 0:
            raise SessionCodecError(f"{field_name} keys must be canonical positive IDs")
        clean[key] = _require_int(sequence, f"{field_name}[{key}]", minimum=0)
        if clean[key] > maximum:
            raise SessionCodecError(f"{field_name}[{key}] exceeds sequence {maximum}")
    return clean


def _valid_timestamp(value: str) -> bool:
    match = re.fullmatch(r"(\d{2,3}):(\d{2}):(\d{2}),(\d{3})", value)
    if not match:
        return False
    hours, minutes, seconds, milliseconds = map(int, match.groups())
    return minutes < 60 and seconds < 60 and milliseconds < 1000 and hours <= 999


def _is_real_translation(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        from subforge_app.line_splitter import EMPTY_PLACEHOLDER

        return value != EMPTY_PLACEHOLDER
    except Exception:  # pragma: no cover
        return True


def _id_list(value: Any, field_name: str) -> list[int]:
    if not isinstance(value, (list, tuple)):
        raise SessionCodecError(f"{field_name} must be a list")
    values = [_require_int(item, field_name, minimum=1) for item in value]
    if len(values) != len(set(values)):
        raise SessionCodecError(f"{field_name} must not contain duplicate IDs")
    return values


def _int_list(value: Any, field_name: str) -> list[int]:
    if not isinstance(value, (list, tuple)):
        raise SessionCodecError(f"{field_name} must be a list")
    values = [_require_int(item, field_name, minimum=0) for item in value]
    if len(values) != len(set(values)):
        raise SessionCodecError(f"{field_name} must not contain duplicates")
    return values


def _id_batches(value: Any) -> list[list[int]]:
    if not isinstance(value, (list, tuple)):
        raise SessionCodecError("operation.batch_plan must be a list")
    return [_id_list(batch, "operation.batch_plan item") for batch in value]


def _safe_json_value(value: Any, field_name: str) -> Any:
    if isinstance(value, Mapping):
        clean = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SessionCodecError(f"{field_name} keys must be strings")
            if key.lower() in _FORBIDDEN_KEYS:
                raise UnsafeSessionData(f"forbidden persisted field: {key}")
            clean[key] = _safe_json_value(item, f"{field_name}.{key}")
        return clean
    if isinstance(value, (list, tuple)):
        return [_safe_json_value(item, field_name) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise SessionCodecError(f"{field_name} is not JSON-safe")


def _require_mapping(value: Any, name: str) -> None:
    if not isinstance(value, Mapping):
        raise SessionCodecError(f"{name} must be an object")
    for key in value:
        if isinstance(key, str) and key.lower() in _FORBIDDEN_KEYS:
            raise UnsafeSessionData(f"forbidden persisted field: {key}")


def _reject_unknown(value: Mapping[str, Any], allowed: frozenset[str], name: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise SessionCodecError(f"unknown {name} fields: {', '.join(sorted(map(str, unknown)))}")


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise SessionCodecError(f"{name} must be a string")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise SessionCodecError(f"{name} must be a boolean")
    return value


def _require_int(value: Any, name: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise SessionCodecError(f"{name} must be an integer >= {minimum}")
    return value


def _require_number(value: Any, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        raise SessionCodecError(f"{name} must be a finite number")
    return float(value)


def _digest_or_empty(value: Any, name: str) -> str:
    text = _string(value, name)
    if text and not re.fullmatch(r"[0-9a-f]{32,64}", text):
        raise SessionCodecError(f"{name} must be a lowercase hexadecimal digest")
    return text


_CATALOG_KEYS = frozenset({"version", "catalog_revision", "active_document_id", "documents", "tombstones"})
_CATALOG_ENTRY_KEYS = frozenset(
    {
        "document_id", "name", "source_path", "origin", "visible", "updated_at", "status",
        "translated_count", "total_count", "untranslated_count", "saved_count", "last_error",
        "document_revision", "source_sha256", "timeline_digest", "source_conflict", "source_missing",
        "source_changed", "operation_pending", "pending_operation_summary", "source_video_path",
        "submission_record_id", "video_link_state",
    }
)
_TOMBSTONE_KEYS = frozenset({"document_id", "deletion_revision", "deleted_at"})
_DOCUMENT_KEYS = frozenset(
    {"version", "document_id", "document_revision", "write_sequence", "created_at", "updated_at", "source", "subtitles", "translations", "operation", "export_state", "media_refs"}
)
_SOURCE_KEYS = frozenset(
    {"document_id", "source_path", "size", "mtime_ns", "sha256", "path_aliases", "origin", "timeline_digest", "source_missing", "source_changed", "source_conflict"}
)
_SUBTITLE_KEYS = frozenset({"cues", "structure_edited", "applied_rules_identity", "diagnostics", "timeline_digest"})
_CUE_KEYS = frozenset({"id", "start", "end", "baseline_text", "processed_text"})
_DIAGNOSTIC_KEYS = frozenset({"block_index", "reason", "detail"})
_TRANSLATION_KEYS = frozenset({"raw", "display", "translation_fingerprint", "config_fingerprints", "mixed_source", "source_lang", "target_lang", "provider", "model"})
_OPERATION_KEYS = frozenset(
    {"operation_id", "generation", "action", "state", "target_ids", "selected_ids", "whole_document", "input_digest", "progress_contract_version", "contract", "batch_plan", "completed_batches", "partial_success", "per_id_sequence", "failed_ids", "missing_ids", "pause_reason", "last_error", "pending_summary", "progress_state"}
)
_EXPORT_KEYS = frozenset({"status", "committed_paths", "output_policy", "error_summary"})
_OUTPUT_POLICY_KEYS = frozenset({"auto_export", "package_export", "output_dir", "filename_mode"})
_MEDIA_KEYS = frozenset({"source_video_path", "submission_record_id", "video_link_state", "last_media_size", "last_media_mtime_ns"})
_PROGRESS_BATCH_KEYS = frozenset({"translations", "sequence", "target_ids", "completed", "per_id_sequence"})
