"""GUI-facing orchestration for durable translation sessions.

The store and codec stay Qt-free. This manager owns one FIFO writer thread so
translation workers can wait for a durable checkpoint without doing disk I/O in
the GUI thread or racing each other through read/modify/write cycles.
"""

from __future__ import annotations

import copy
import hashlib
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from PyQt5.QtCore import QObject, Qt, pyqtSignal

from core.subtitles.model import SubtitleDocument, TranslationInput
from subforge_app.progress_manager import ProgressManager, build_progress_contract
from subforge_app.translation_session import (
    DocumentStatus,
    PersistentOperationBinding,
    SessionCodecError,
    SessionRestoreResult,
    TranslationDocumentView,
    decode_document,
    encode_catalog,
    encode_document,
    new_document_id,
    timeline_digest,
    validate_document_id,
)
from subforge_app.translation_session_store import (
    SessionStoreError,
    SessionWriteBlocked,
    TranslationSessionStore,
)


class StaleOperationError(RuntimeError):
    """A checkpoint belongs to a superseded or removed document operation."""


class SourceConflictError(RuntimeError):
    """The source file changed or disappeared and needs an explicit user choice."""


@dataclass(frozen=True)
class CheckpointReceipt:
    document_id: str
    write_sequence: int
    saved_count: int
    saved: bool = True


class TranslationCheckpointSink:
    """Thread-safe, binding-specific checkpoint API used by translators."""

    def commit_chunk(
        self,
        binding: PersistentOperationBinding,
        delta: Mapping[int, str],
        *,
        batch_index: Optional[int] = None,
        sub_batch_id: Optional[str] = None,
        target_ids: Iterable[int] = (),
        completed: bool = False,
        error_summary: str = "",
    ) -> CheckpointReceipt:
        raise NotImplementedError

    def finish_operation(
        self,
        binding: PersistentOperationBinding,
        *,
        status: str,
        missing_ids: Iterable[int] = (),
        error_summary: str = "",
        pause_reason: str = "",
    ) -> CheckpointReceipt:
        raise NotImplementedError


@dataclass
class _Ticket:
    event: threading.Event
    result: Any = None
    error: Optional[BaseException] = None


class _BoundCheckpointSink(TranslationCheckpointSink):
    def __init__(
        self,
        manager: "TranslationSessionManager",
        binding: PersistentOperationBinding,
        progress: ProgressManager,
    ) -> None:
        self._manager = manager
        self.binding = binding
        self._progress = progress

    def commit_chunk(
        self,
        binding: PersistentOperationBinding,
        delta: Mapping[int, str],
        *,
        batch_index: Optional[int] = None,
        sub_batch_id: Optional[str] = None,
        target_ids: Iterable[int] = (),
        completed: bool = False,
        error_summary: str = "",
    ) -> CheckpointReceipt:
        self._manager._validate_binding(binding, self.binding, allow_pending=True)
        if batch_index is not None:
            self._progress.record_partial(
                batch_index,
                delta,
                target_ids=target_ids or None,
                completed=completed,
            )
        return self._manager._submit_wait(
            lambda: self._manager._commit_chunk_impl(
                binding,
                dict(delta),
                batch_index=batch_index,
                sub_batch_id=sub_batch_id,
                target_ids=tuple(target_ids),
                completed=completed,
                error_summary=error_summary,
                progress_state=self._progress.to_state(),
            )
        )

    def finish_operation(
        self,
        binding: PersistentOperationBinding,
        *,
        status: str,
        missing_ids: Iterable[int] = (),
        error_summary: str = "",
        pause_reason: str = "",
    ) -> CheckpointReceipt:
        self._manager._validate_binding(binding, self.binding, allow_pending=True)
        return self._manager._submit_wait(
            lambda: self._manager._finish_operation_impl(
                binding,
                status=status,
                missing_ids=tuple(missing_ids),
                error_summary=error_summary,
                pause_reason=pause_reason,
                progress_state=self._progress.to_state(),
            )
        )


class _DisabledCheckpointSink(TranslationCheckpointSink):
    def __init__(self, binding: PersistentOperationBinding, manager) -> None:
        self._manager = manager
        self.binding = binding
        self._sequence = 0

    def commit_chunk(self, binding, delta, **kwargs) -> CheckpointReceipt:
        self._manager._validate_binding(binding, self.binding)
        if binding != self.binding:
            raise StaleOperationError("checkpoint binding changed")
        self._sequence += 1
        return CheckpointReceipt(binding.document_id, self._sequence, 0, saved=False)

    def finish_operation(self, binding, **kwargs) -> CheckpointReceipt:
        self._manager._validate_binding(binding, self.binding, allow_pending=True)
        if binding != self.binding:
            raise StaleOperationError("checkpoint binding changed")
        return self._manager._submit_wait(lambda: self._manager._finish_operation_impl(
            binding, status=kwargs.get("status", "stopped"),
            missing_ids=tuple(kwargs.get("missing_ids", ())),
            error_summary=kwargs.get("error_summary", ""),
            pause_reason=kwargs.get("pause_reason", ""), progress_state={}))


class TranslationSessionManager(QObject):
    """Stable subtitle document identities and serialized resume persistence."""

    document_saved = pyqtSignal(str, int)
    save_failed = pyqtSignal(str, str)
    catalog_changed = pyqtSignal()
    _callback_ready = pyqtSignal(object, object)
    dispatcher_factory = None

    def __init__(
        self,
        document_manager=None,
        *,
        app_root: str | Path | None = None,
        enabled: bool = True,
        store: Optional[TranslationSessionStore] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.document_manager = document_manager
        self._gui_thread_id = threading.get_ident()
        self._store = store or TranslationSessionStore(app_root=app_root)
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._queue: queue.Queue = queue.Queue()
        self._writer_active = False
        self._writer_thread_id: Optional[int] = None
        self._dispatcher = type(self).dispatcher_factory() if type(self).dispatcher_factory else None
        self._writer_thread = threading.Thread(
            target=self._writer_main,
            name="LinguaForgeTranslationSessionWriter",
            daemon=True,
        )
        if self._dispatcher is None:
            self._writer_thread.start()
        self._callback_ready.connect(self._deliver_callback, Qt.QueuedConnection)
        self._catalog: dict[str, Any] = encode_catalog({})
        self._entries: dict[str, dict[str, Any]] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._documents: dict[str, SubtitleDocument] = {}
        self._object_ids: dict[int, str] = {}
        self._path_ids: dict[str, str] = {}
        self._process_revisions: dict[str, int] = {}
        self._progress: dict[str, ProgressManager] = {}
        self._active_bindings: dict[str, PersistentOperationBinding] = {}
        self._physical_bindings: dict[str, PersistentOperationBinding] = {}
        self._sinks: dict[str, _BoundCheckpointSink] = {}
        self._pending_delta: dict[str, dict[int, str]] = {}
        self._pending_forget: dict[str, bool] = {}
        self._save_errors: dict[str, str] = {}
        self._failed_tasks: dict[str, Callable[[], Any]] = {}
        self._run_enabled: dict[str, bool] = {}
        self._snapshots: dict[str, Any] = {}
        self._checked_source_identities: dict[str, tuple[str, str, str]] = {}
        self._source_check_tokens: dict[str, str] = {}
        self._resolved_source_conflicts: dict[str, tuple[str, str, str]] = {}
        self._prepared_inputs: dict[str, TranslationInput] = {}
        self._ephemeral_ids: set[str] = set()
        self._unregistered_ids: set[str] = set()
        self._last_error = ""
        self._closed = False

    # -- simple, memory-only queries --------------------------------------
    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, value: bool) -> None:
        was_enabled = self._enabled
        self._enabled = bool(value)
        if self._enabled and not was_enabled:
            for document_id in tuple(self._ephemeral_ids):
                document = copy.deepcopy(self._documents[document_id])
                origin = self._entries[document_id]["origin"]
                self._submit_async(lambda document_id=document_id, document=document, origin=origin:
                    self._ensure_document_impl(document_id, document, origin, None), failure_key=document_id)

    @property
    def busy(self) -> bool:
        return self._writer_active or not self._queue.empty()

    @property
    def has_pending_writes(self) -> bool:
        return self.busy or bool(self._pending_delta)

    @property
    def last_error(self) -> str:
        return self._last_error

    def document_id_for_path(self, path: str) -> Optional[str]:
        return self._path_ids.get(_path_key(path))

    def list_document_views(
        self, include_hidden: bool = False
    ) -> tuple[TranslationDocumentView, ...]:
        with self._lock:
            entries = tuple(self._entries.values())
            views = [self._view_from_entry(entry) for entry in entries]
        if not include_hidden:
            views = [view for view in views if view.visible]
        return tuple(views)

    def document_for_id(self, document_id: str) -> SubtitleDocument:
        """Return only an already hydrated in-memory document; no sync I/O."""
        document_id = validate_document_id(document_id)
        with self._lock:
            document = self._documents.get(document_id)
            if document is None:
                raise KeyError(f"document {document_id} is not hydrated")
            return document

    def prepared_input_for(self, document_id: str) -> TranslationInput:
        document_id = validate_document_id(document_id)
        with self._lock:
            value = self._prepared_inputs.get(document_id)
            if value is None:
                raise KeyError(f"document {document_id} has no prepared operation input")
            return value

    def progress_for(self, binding: PersistentOperationBinding) -> ProgressManager:
        self._validate_binding(binding, binding)
        with self._lock:
            progress = self._progress.get(binding.document_id)
            if progress is None:
                raise KeyError(f"document {binding.document_id} has no operation progress")
            return progress

    def operation_for_document(self, document_id: str) -> dict[str, Any]:
        """Return a defensive copy of the public operation summary/state."""
        document_id = validate_document_id(document_id)
        with self._lock:
            record = self._records.get(document_id)
            if record is None:
                return {}
            return copy.deepcopy(record.get("operation", {}))

    # -- asynchronous GUI entry points ------------------------------------
    def restore_catalog_async(self, callback: Optional[Callable[[Any], None]] = None) -> None:
        self._submit_async(self._restore_catalog_impl, callback)

    def check_source_identity_async(self, document_id: str, callback=None) -> None:
        """Check current source bytes on the writer before GUI task admission."""
        document_id = validate_document_id(document_id)
        def check():
            payload = copy.deepcopy(self._records.get(document_id))
            if payload is None:
                payload = self._store.read_document(document_id)
            checked = self._refresh_source_status(payload)
            self._refresh_entry(document_id, checked)
            self.catalog_changed.emit()
            with self._lock:
                return self._view_from_entry(self._entries[document_id])
        self._submit_async(check, callback)

    def load_retained_catalog_async(self, callback=None) -> None:
        """Expose saved tasks for explicit management without replacing live work."""
        def load():
            catalog = self._store.read_catalog()
            tombstones = {entry["document_id"] for entry in catalog["tombstones"]}
            registered = {entry["document_id"] for entry in catalog["documents"]}
            with self._lock:
                for entry in catalog["documents"]:
                    document_id = entry["document_id"]
                    if document_id in tombstones or document_id in self._entries:
                        continue
                    retained = dict(entry)
                    retained["visible"] = False
                    retained["status"] = DocumentStatus.HIDDEN.value
                    self._entries[document_id] = retained
                    key = _path_key(retained["source_path"])
                    if key:
                        self._path_ids.setdefault(key, document_id)
                self._catalog["documents"] = list(self._entries.values())
                self._catalog["tombstones"] = catalog["tombstones"]
                self._catalog["catalog_revision"] = max(self._catalog["catalog_revision"], catalog["catalog_revision"])
            # Only explicit task management scans unattached bodies. A bad body
            # does not hide healthy caches or mutate the unknown original bytes.
            for document_id in self._store.list_document_ids():
                if document_id in registered or document_id in tombstones or document_id in self._entries:
                    continue
                try:
                    payload = self._store.inspect_document(document_id)
                except (OSError, SessionStoreError, SessionCodecError) as error:
                    self._last_error = str(error)
                    continue
                entry = self._entry_from_payload(payload, visible=False)
                with self._lock:
                    self._entries[document_id] = entry
                    self._records[document_id] = payload
                    self._unregistered_ids.add(document_id)
                    key = _path_key(entry["source_path"])
                    if key:
                        self._path_ids.setdefault(key, document_id)
            with self._lock:
                self._catalog["documents"] = list(self._entries.values())
            return self.list_document_views(include_hidden=True)
        self._submit_async(load, callback)

    def document_for_id_async(
        self, document_id: str, callback: Optional[Callable[[Any], None]] = None
    ) -> None:
        document_id = validate_document_id(document_id)
        with self._lock:
            cached = self._documents.get(document_id)
            entry = self._entries.get(document_id)
            identity = self._publication_identity(entry) if entry is not None else None
            closed = self._closed
        if cached is not None or closed:
            def publish_cached(value):
                try:
                    with self._lock:
                        self._validate_document_publication(
                            document_id, identity, require_path_owner=False
                        )
                        if self._documents.get(document_id) is not value:
                            raise StaleOperationError("cached document has been superseded")
                except Exception as error:
                    value = error
                if callback is not None:
                    callback(value)
            self._dispatch_callback(publish_cached, cached)
            return
        def publish(value):
            if not isinstance(value, BaseException):
                try:
                    value = self._publish_document(document_id, value, identity=identity)
                except Exception as error:
                    value = error
            if callback is not None:
                callback(value)
        self._submit_async(lambda: self._load_document_payload(document_id), publish)

    def prepare_operations_async(
        self,
        document_ids: Sequence[str],
        inputs: Sequence[TranslationInput] | Mapping[str, TranslationInput],
        snapshot: Any,
        action: str,
        callback: Optional[Callable[[Any], None]] = None,
    ) -> None:
        frozen_inputs = copy.deepcopy(inputs)
        frozen_documents = {value: copy.deepcopy(self.document_for_id(value)) for value in document_ids}
        self._submit_async(
            lambda: self._prepare_operations_impl(
                tuple(document_ids), frozen_inputs, snapshot, action, frozen_documents
            ),
            callback,
        )

    def flush_async(self, callback: Optional[Callable[[Any], None]] = None) -> None:
        self._submit_async(self._flush_impl, callback)

    def cancel_prepared_operations_async(self, bindings, callback=None) -> None:
        """Release preparations abandoned before worker admission, off the GUI."""
        frozen = tuple(bindings)
        def cancel():
            receipts = []
            for binding in frozen:
                if self._active_bindings.get(binding.document_id) != binding:
                    continue
                progress = self._progress.get(binding.document_id)
                task = self._prepared_inputs.get(binding.document_id)
                targets = task.operation_target_ids if task is not None else ()
                completed = progress.get_all_translations() if progress is not None else {}
                receipts.append(self._finish_operation_impl(binding, status="paused",
                    missing_ids=tuple(value for value in targets or () if value not in completed),
                    error_summary="", pause_reason="cancelled_before_start",
                    progress_state=progress.to_state() if progress is not None else {}))
            return tuple(receipts)
        self._submit_async(cancel, callback)

    def retry_pending_async(
        self,
        document_id: Optional[str] = None,
        callback: Optional[Callable[[Any], None]] = None,
    ) -> None:
        if document_id is not None:
            document_id = validate_document_id(document_id)
        self._submit_async(lambda: self._retry_pending_impl(document_id), callback)

    # -- synchronous domain methods (worker / pure model callers) ----------
    def restore_catalog(self) -> SessionRestoreResult:
        return self._submit_wait(self._restore_catalog_impl)

    def ensure_document(self, document: SubtitleDocument, *, origin: str) -> str:
        if origin not in {"manual", "online_subtitle", "whisper", "restored"}:
            raise ValueError(f"unsupported document origin: {origin}")
        source_path = str(document.path or "")
        path_key = _path_key(source_path)
        with self._lock:
            existing_id = self._object_ids.get(id(document))
            if existing_id:
                return existing_id
            path_existing = self._path_ids.get(path_key)
            if path_existing and self._documents.get(path_existing) is document:
                return path_existing
            document_id = new_document_id()
            previous_id = path_existing
            frozen = copy.deepcopy(document)
            self._documents[document_id] = document
            self._object_ids[id(document)] = document_id
            self._path_ids[path_key] = document_id
            self._process_revisions[document_id] = 1
            if self.document_manager is not None:
                self.document_manager.bind_document_id(source_path, document_id)
            if self.document_manager is not None:
                self._process_revisions[document_id] = self.document_manager.revision(source_path) or 1
            self._entries[document_id] = self._initial_entry(document_id, document, origin)
            if not self._enabled:
                self._ephemeral_ids.add(document_id)
            persist = self._enabled
        self._submit_async(
            lambda: self._ensure_document_impl(document_id, frozen, origin, previous_id, persist=persist),
            failure_key=document_id,
        )
        if self.document_manager is not None:
            self.document_manager.bind_document_id(source_path, document_id)
        return document_id

    def set_active(self, document_id: Optional[str]) -> None:
        if document_id is not None:
            document_id = validate_document_id(document_id)
        with self._lock:
            if document_id is not None and document_id not in self._entries:
                raise KeyError(document_id)
            self._catalog["active_document_id"] = document_id
        if self._enabled:
            self._submit_async(lambda: self._persist_catalog_impl(), failure_key="catalog")

    def prepare_operations(
        self,
        document_ids: Sequence[str],
        inputs: Sequence[TranslationInput] | Mapping[str, TranslationInput],
        snapshot: Any,
        action: str,
    ) -> tuple[PersistentOperationBinding, ...]:
        frozen_documents = {value: copy.deepcopy(self.document_for_id(value)) for value in document_ids}
        return self._submit_wait(
            lambda: self._prepare_operations_impl(
                tuple(document_ids), copy.deepcopy(inputs), snapshot, action, frozen_documents
            )
        )

    def sink_for(self, binding: PersistentOperationBinding) -> TranslationCheckpointSink:
        self._validate_binding(binding, binding)
        with self._lock:
            if not self._run_enabled.get(binding.document_id, False):
                return _DisabledCheckpointSink(binding, self)
            sink = self._sinks.get(binding.document_id)
            if sink is None or sink.binding != binding:
                raise StaleOperationError("no active checkpoint sink for this binding")
            return sink

    def update_document(
        self, document_id: str, document: SubtitleDocument, *, reason: str
    ) -> None:
        document_id = validate_document_id(document_id)
        frozen = copy.deepcopy(document)
        with self._lock:
            self._documents[document_id] = document
            revision = self.document_manager.revision(document.path) if self.document_manager else None
            if (revision or 0) <= self._process_revisions.get(document_id, 0):
                revision = self.document_manager.touch(document.path) if self.document_manager else self._process_revisions.get(document_id, 0) + 1
            if revision is not None:
                self._process_revisions[document_id] = revision
        persist = self._enabled or self._run_enabled.get(document_id, False)
        self._submit_async(
            lambda: self._update_document_impl(document_id, frozen, reason, persist=persist),
            failure_key=document_id,
        )

    def export_state_for_document(self, document_id):
        """Read the hydrated export DTO without disk access."""
        document_id = validate_document_id(document_id)
        with self._lock:
            return copy.deepcopy(self._records[document_id]["export_state"])

    def update_export_state(self, document_id, status, *, committed_paths=(),
                            output_policy=None, error_summary=""):
        document_id = validate_document_id(document_id)
        frozen = copy.deepcopy({"status": status, "committed_paths": list(committed_paths),
            "output_policy": output_policy or {}, "error_summary": error_summary})
        persist = self._enabled or self._run_enabled.get(document_id, False)
        self._submit_async(lambda: self._update_export_state_impl(document_id, frozen, persist),
                           failure_key=document_id)

    def _update_export_state_impl(self, document_id, export_state, persist):
        candidate = copy.deepcopy(self._records.get(document_id))
        if candidate is None:
            candidate = self._store.read_document(document_id)
        candidate["export_state"] = export_state
        candidate["updated_at"] = time.time()
        candidate["write_sequence"] += 1
        candidate = encode_document(candidate)
        if persist:
            self._store.write_document(candidate)
        self._refresh_entry(document_id, candidate)
        if persist:
            self._persist_catalog_impl()
        else:
            self.catalog_changed.emit()

    def set_media_refs(
        self,
        document_id: str,
        *,
        source_video_path: str,
        submission_record_id: str,
        video_link_state: str,
        last_media_size: Optional[int],
        last_media_mtime_ns: Optional[int],
    ) -> None:
        document_id = validate_document_id(document_id)
        refs = {
            "source_video_path": source_video_path,
            "submission_record_id": submission_record_id,
            "video_link_state": video_link_state,
            "last_media_size": last_media_size,
            "last_media_mtime_ns": last_media_mtime_ns,
        }
        persist = self._enabled or self._run_enabled.get(document_id, False)
        self._submit_async(lambda: self._set_media_refs_impl(document_id, refs, persist=persist), failure_key=document_id)

    def relocate_documents(self, path_map: Mapping[str, str]) -> None:
        moves = {_path_key(old): str(new) for old, new in path_map.items()}
        self._submit_async(lambda: self._relocate_documents_impl(moves), failure_key="relocate")

    def forget_documents(
        self, document_ids: Iterable[str], *, delete_checkpoint: bool = False
    ) -> tuple[str, ...]:
        ids = tuple(dict.fromkeys(validate_document_id(value) for value in document_ids))
        with self._lock:
            deferred = []
            for document_id in ids:
                if document_id in self._active_bindings or document_id in self._physical_bindings:
                    self._pending_forget[document_id] = bool(delete_checkpoint)
                    deferred.append(document_id)
        immediate = tuple(value for value in ids if value not in deferred)
        if immediate:
            self._submit_async(
                lambda: self._forget_documents_impl(immediate, delete_checkpoint), failure_key="forget"
            )
        return tuple(deferred)

    def mark_operations_running(self, bindings: Iterable[PersistentOperationBinding]) -> None:
        """Hold removal until the caller observes physical worker cleanup."""
        with self._lock:
            for binding in bindings:
                self._validate_binding(binding, binding)
                self._physical_bindings[binding.document_id] = binding

    def operations_cleaned(self, bindings: Iterable[PersistentOperationBinding]) -> None:
        """Release only matching runs; late cleanup cannot release a new run."""
        frozen = tuple(bindings)
        self._submit_async(lambda: self._operations_cleaned_impl(frozen), failure_key="cleanup")

    def operations_started(self, bindings: Iterable[PersistentOperationBinding]) -> None:
        """Publish successful admission without clearing an early checkpoint."""
        for binding in tuple(bindings):
            self._submit_async(lambda binding=binding: self._operations_started_impl(binding),
                               failure_key=binding.document_id)

    def _operations_started_impl(self, binding) -> None:
        document_id = binding.document_id
        previous = self._records.get(document_id)
        if previous is None:
            return
        operation = previous["operation"]
        if (operation["operation_id"], operation["generation"]) != (binding.operation_id, binding.generation):
            return
        if operation["action"] != "retranslate" or not self._run_enabled.get(document_id, True):
            return
        candidate = copy.deepcopy(previous)
        newly_committed = set(operation["partial_success"])
        stale_targets = {str(value) for value in operation["target_ids"]} - newly_committed
        for field in ("raw", "display"):
            for sub_id in stale_targets:
                candidate["translations"][field].pop(sub_id, None)
        if candidate["translations"] == previous["translations"]:
            return
        candidate["write_sequence"] += 1
        candidate["updated_at"] = time.time()
        candidate = encode_document(candidate)
        # A failed metadata write is retried against the current payload, never
        # against a stale empty document that could erase a later checkpoint.
        self._failed_tasks[document_id] = lambda: self._operations_started_impl(binding)
        self._store.write_document(candidate)
        self._refresh_entry(document_id, candidate)
        self._persist_catalog_impl()
        self._failed_tasks.pop(document_id, None)

    def _operations_cleaned_impl(self, bindings) -> None:
        with self._lock:
            for binding in bindings:
                document_id = binding.document_id
                if self._physical_bindings.get(document_id) != binding:
                    continue
                self._physical_bindings.pop(document_id, None)
                self._apply_pending_forget(document_id)

    def _apply_pending_forget(self, document_id) -> None:
        if (document_id in self._physical_bindings or document_id in self._active_bindings
                or document_id in self._save_errors):
            return
        if document_id in self._pending_forget:
            delete_checkpoint = self._pending_forget.pop(document_id)
            self._forget_documents_impl((document_id,), delete_checkpoint)

    def restore_hidden_documents(self, document_ids: Iterable[str]) -> None:
        ids = tuple(dict.fromkeys(validate_document_id(value) for value in document_ids))
        self._submit_async(lambda: self._restore_hidden_impl(ids), failure_key="catalog")

    def allow_saved_working_document(self, document_id: str, *, source_check_token: str) -> None:
        """Authorize cached work for the last checked source identity only."""
        document_id = validate_document_id(document_id)
        with self._lock:
            identity = self._checked_source_identities.get(document_id)
            if (identity is None or not source_check_token
                    or self._source_check_tokens.get(document_id) != source_check_token):
                raise SourceConflictError("source identity must be checked before choosing cached work")
            self._resolved_source_conflicts[document_id] = identity

    def flush(self) -> None:
        self._submit_wait(self._flush_impl)

    def retry_pending(self, document_id: Optional[str] = None) -> tuple[CheckpointReceipt, ...]:
        if document_id is not None:
            document_id = validate_document_id(document_id)
        return self._submit_wait(lambda: self._retry_pending_impl(document_id))

    def shutdown(self, wait: bool = True) -> None:
        if not wait:
            with self._lock:
                already_closed = self._closed
                self._closed = True
            # The writer exits on the first sentinel; a second one would stay
            # queued forever and keep ``busy`` true after the window closed.
            if self._dispatcher is None and not already_closed:
                self._queue.put(None)
            return
        if self._closed:
            return
        try:
            self.flush()
        except Exception:
            if wait:
                raise
        with self._lock:
            self._closed = True
        if self._dispatcher is not None:
            return
        self._queue.put(None)
        if wait and threading.current_thread() is not self._writer_thread:
            self._writer_thread.join()

    # -- writer queue ------------------------------------------------------
    def _submit_wait(self, function: Callable[[], Any]) -> Any:
        if self._closed:
            raise RuntimeError("session manager is closed")
        if self._dispatcher is not None:
            return self._dispatcher.call(function)
        if threading.get_ident() == self._writer_thread_id:
            return function()
        ticket = _Ticket(threading.Event())
        self._queue.put((function, ticket, None))
        ticket.event.wait()
        if ticket.error is not None:
            raise ticket.error
        return ticket.result

    def _submit_async(
        self, function: Callable[[], Any], callback: Optional[Callable[[Any], None]] = None,
        *, failure_key: Optional[str] = None,
    ) -> None:
        original = function
        def tracked():
            try:
                result = original()
            except Exception as error:
                if failure_key is not None:
                    self._failed_tasks[failure_key] = original
                    self._mark_save_failed(failure_key, error)
                raise
            if failure_key is not None:
                self._failed_tasks.pop(failure_key, None)
                self._save_errors.pop(failure_key, None)
            return result
        if self._closed:
            if callback is not None:
                self._callback_ready.emit(callback, RuntimeError("session manager is closed"))
            return
        ticket = _Ticket(threading.Event())
        if self._dispatcher is not None:
            self._dispatcher.submit(tracked, lambda value: self._dispatch_callback(callback, value)
                                    if callback is not None else None)
            return
        self._queue.put((tracked, ticket, callback))

    def _writer_main(self) -> None:
        self._writer_thread_id = threading.get_ident()
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            function, ticket, callback = item
            self._writer_active = True
            try:
                ticket.result = function()
                if not self._save_errors:
                    self._last_error = ""
            except BaseException as exc:
                ticket.error = exc
                self._last_error = str(exc)
            finally:
                ticket.event.set()
                self._writer_active = False
                self._queue.task_done()
                if callback is not None:
                    value = ticket.error if ticket.error is not None else ticket.result
                    self._callback_ready.emit(callback, value)

    @staticmethod
    def _deliver_callback(callback: Callable[[Any], None], value: Any) -> None:
        callback(value)

    def _dispatch_callback(self, callback, value):
        if threading.get_ident() == self._gui_thread_id:
            callback(value)
        else:
            self._callback_ready.emit(callback, value)

    # -- catalog and lazy restore -----------------------------------------
    def _restore_catalog_impl(self) -> SessionRestoreResult:
        catalog = self._store.read_catalog()
        tombstones = {item["document_id"] for item in catalog["tombstones"]}
        docs = [entry for entry in catalog["documents"] if entry["document_id"] not in tombstones]
        catalog["documents"] = docs
        known = {entry["document_id"] for entry in docs}
        orphans = tuple(value for value in self._store.list_document_ids() if value not in known and value not in tombstones)
        with self._lock:
            self._catalog = catalog
            self._entries = {}
            self._path_ids = {}
            for entry in docs:
                current = dict(entry)
                if current["status"] in {
                    DocumentStatus.QUEUED.value,
                    DocumentStatus.PREPARING.value,
                    DocumentStatus.RUNNING.value,
                    DocumentStatus.STOP_REQUESTED.value,
                    DocumentStatus.DRAINING.value,
                }:
                    current["status"] = DocumentStatus.PAUSED.value
                    current["operation_pending"] = True
                    current["pending_operation_summary"] = (
                        current["pending_operation_summary"] or "上次运行中断，等待继续"
                    )
                if not current["visible"]:
                    current["status"] = DocumentStatus.HIDDEN.value
                self._entries[current["document_id"]] = current
                if current["source_path"]:
                    self._path_ids[_path_key(current["source_path"])] = current["document_id"]
            for document_id in list(self._records):
                if document_id not in known:
                    self._records.pop(document_id, None)
                    self._documents.pop(document_id, None)
            self._catalog["documents"] = list(self._entries.values())
            active = catalog.get("active_document_id")
            if active not in self._entries or not self._entries[active]["visible"]:
                active = None
                self._catalog["active_document_id"] = None
        errors = tuple(self._store.last_errors.values())
        if self._store.last_errors:
            self._last_error = next(iter(self._store.last_errors.values()))
        return SessionRestoreResult(
            active_document_id=active,
            document_ids=tuple(self._entries),
            hidden_document_ids=tuple(
                key for key, entry in self._entries.items() if not entry["visible"]
            ),
            orphan_document_ids=orphans,
            errors=errors,
            catalog_revision=int(catalog.get("catalog_revision", 0)),
            enabled=self._enabled,
        )

    def _load_document_payload(self, document_id: str) -> dict[str, Any]:
        payload = self._store.read_document(document_id)
        return self._refresh_source_status(payload)

    @staticmethod
    def _publication_identity(entry):
        return tuple(entry.get(key) for key in (
            "document_id", "source_path", "source_sha256", "timeline_digest"
        ))

    def _validate_document_publication(self, document_id, identity, *, require_path_owner=True):
        # Caller holds the manager lock; this check performs no disk access.
        entry = self._entries.get(document_id)
        if (self._closed or entry is None or document_id in self._pending_forget
                or any(item["document_id"] == document_id
                       for item in self._catalog["tombstones"])):
            raise StaleOperationError("document is closed or removed")
        if identity is None or self._publication_identity(entry) != identity:
            raise StaleOperationError("catalog document identity has changed")
        owner = self._path_ids.get(_path_key(entry["source_path"]))
        if require_path_owner and owner is not None and owner != document_id:
            raise StaleOperationError("source path belongs to a newer document")

    def _publish_document(
        self, document_id: str, payload: Mapping[str, Any], *, identity
    ) -> SubtitleDocument:
        # Called from the queued GUI completion, never by the writer.
        payload = copy.deepcopy(payload)
        with self._lock:
            self._validate_document_publication(document_id, identity)
            if (payload["document_id"] != document_id
                    or _path_key(payload["source"]["source_path"])
                    != _path_key(self._entries[document_id]["source_path"])):
                raise StaleOperationError("saved document source has changed")
            cached = self._documents.get(document_id)
            if cached is not None:
                return cached
        work_state = _document_work_state(payload)
        document = SubtitleDocument.from_work_state(work_state)
        operation = payload["operation"]
        if operation["state"] in {
            DocumentStatus.QUEUED.value,
            DocumentStatus.PREPARING.value,
            DocumentStatus.RUNNING.value,
            DocumentStatus.STOP_REQUESTED.value,
            DocumentStatus.DRAINING.value,
        }:
            operation["state"] = DocumentStatus.PAUSED.value
            operation["pause_reason"] = "previous_run_interrupted"
            operation["pending_summary"] = "上次程序退出或中断，点击继续后恢复"
        with self._lock:
            self._validate_document_publication(document_id, identity)
            cached = self._documents.get(document_id)
            if cached is not None:
                return cached
            if self.document_manager is not None:
                if self.document_manager.get(document.path) is not None:
                    raise StaleOperationError("a newly imported document superseded the saved body")
                process_revision = self.document_manager.restore_document(
                    document, document_id=document_id
                )
            else:
                process_revision = max(1, int(payload["document_revision"]) + 1)
            self._documents[document_id] = document
            self._records[document_id] = payload
            self._process_revisions[document_id] = process_revision
            self._path_ids[_path_key(document.path)] = document_id
            entry = self._entry_from_payload(
                payload,
                visible=self._entries.get(document_id, {}).get("visible", True),
            )
            entry["document_revision"] = process_revision
            self._entries[document_id] = entry
        return document

    def _document_for_id_impl(self, document_id: str) -> SubtitleDocument:
        # Preparation requires a GUI-published working document.
        return self.document_for_id(document_id)

    def _ensure_document_impl(
        self,
        document_id: str,
        document: SubtitleDocument,
        origin: str,
        previous_id: Optional[str],
        *, persist: bool = True,
    ) -> str:
        previous = copy.deepcopy(self._records.get(document_id))
        if previous is not None:
            previous["operation"] = {}
        payload = self._payload_from_document(document_id, document, origin=origin, base=previous)
        if previous is None or not previous["source"].get("sha256"):
            payload = self._capture_source_identity(payload)
        payload["write_sequence"] = 1
        # Keep the accepted identity and frozen content available even when the
        # first body/catalog write fails. Explicit retry must not recapture a
        # different source file under the same working document identity.
        self._records[document_id] = copy.deepcopy(payload)
        if not persist:
            self._refresh_entry(document_id, payload)
            self.catalog_changed.emit()
            return document_id
        self._store.write_document(payload)
        self._ephemeral_ids.discard(document_id)
        with self._lock:
            if previous_id and previous_id in self._entries:
                self._entries[previous_id]["visible"] = False
                self._entries[previous_id]["status"] = DocumentStatus.HIDDEN.value
            entry = self._entry_from_payload(payload, visible=True)
            self._entries[document_id] = entry
            self._records[document_id] = payload
            self._catalog["documents"] = list(self._entries.values())
            self._catalog["catalog_revision"] += 1
        self._write_catalog(self._catalog)
        self._ephemeral_ids.discard(document_id)
        return document_id

    # -- prepare and durable operations -----------------------------------
    def _prepare_operations_impl(
        self,
        document_ids: Sequence[str],
        inputs: Sequence[TranslationInput] | Mapping[str, TranslationInput],
        snapshot: Any,
        action: str,
        frozen_documents: Optional[Mapping[str, SubtitleDocument]] = None,
    ) -> tuple[PersistentOperationBinding, ...]:
        if action not in {"translate", "continue", "retranslate", "selected_retranslate"}:
            raise ValueError(f"unsupported translation action: {action}")
        by_id = self._inputs_by_id(document_ids, inputs)
        run_enabled = bool(getattr(snapshot, "resume_enabled", True))
        bindings = []
        for raw_id in document_ids:
            document_id = validate_document_id(raw_id)
            if document_id in self._save_errors:
                raise SessionStoreError(self._save_errors[document_id])
            if document_id in self._pending_forget:
                raise StaleOperationError("document is waiting to be removed")
            if document_id in self._physical_bindings:
                raise StaleOperationError("previous worker is still being cleaned up")
            task_input = by_id.get(document_id)
            if task_input is None:
                raise ValueError(f"no TranslationInput provided for {document_id}")
            with self._lock:
                payload = copy.deepcopy(self._records.get(document_id))
                document = (frozen_documents or {}).get(document_id)
            if payload is None:
                payload = self._store.read_document(document_id)
                with self._lock:
                    self._records[document_id] = copy.deepcopy(payload)
            if document is None:
                document = self._document_for_id_impl(document_id)
            base = copy.deepcopy(payload)
            cue_ids = {subtitle.id for subtitle in document.subtitles}
            old_targets = set(base["operation"]["target_ids"])
            if not old_targets.issubset(cue_ids):
                base["operation"] = {"generation": base["operation"]["generation"]}
            payload = self._payload_from_document(document_id, document,
                origin=payload["source"]["origin"], base=base)
            payload = self._refresh_source_status(payload)
            status_payload = copy.deepcopy(base)
            for flag in ("source_missing", "source_changed", "source_conflict"):
                status_payload["source"][flag] = payload["source"][flag]
            self._refresh_entry(document_id, status_payload)
            if (
                (payload["source"]["source_conflict"] or payload["source"]["source_missing"])
                and self._resolved_source_conflicts.get(document_id) != self._checked_source_identities.get(document_id)
            ):
                self.catalog_changed.emit()
                raise SourceConflictError(
                    "source file changed or is missing; choose the saved working document explicitly"
                )

            old_operation = payload["operation"]
            if action == "continue" and old_operation["operation_id"]:
                task_input = replace(task_input,
                    selected_ids=(tuple(old_operation["selected_ids"])
                                  if old_operation["selected_ids"] is not None else None),
                    operation_target_ids=tuple(old_operation["target_ids"]))
            contract = build_progress_contract(
                list(task_input.subtitles),
                snapshot.translate_config,
                glossary=snapshot.glossary,
                proper_noun_manager=snapshot.proper_noun_manager,
                detect_texts=task_input.detect_texts,
                selected_ids=task_input.selected_ids,
                api_config=snapshot.api_config,
            )
            old_operation = payload["operation"]
            old_state = old_operation["state"]
            continuing = bool(
                action == "continue"
                and old_operation["operation_id"]
                and old_state in {
                    DocumentStatus.PAUSED.value,
                    DocumentStatus.INCOMPLETE.value,
                    DocumentStatus.FAILED.value,
                    DocumentStatus.SAVE_FAILED.value,
                }
                and old_operation["contract"] == contract
            )
            if continuing:
                operation_id = old_operation["operation_id"]
                generation = max(1, old_operation["generation"] + 1)
                target_ids = list(old_operation["target_ids"])
                selected_ids = old_operation["selected_ids"]
                progress = ProgressManager.from_state(old_operation["progress_state"])
                if not progress.ensure_contract(contract):
                    continuing = False
            if not continuing:
                previous_generation = int(old_operation.get("generation", 0))
                operation_id = uuid.uuid4().hex
                generation = previous_generation + 1
                selected_ids = (
                    list(task_input.selected_ids)
                    if task_input.selected_ids is not None
                    else None
                )
                target_ids = (
                    list(task_input.operation_target_ids)
                    if task_input.operation_target_ids is not None
                    else (
                        list(selected_ids)
                        if selected_ids is not None
                        else [subtitle.id for subtitle in task_input.subtitles]
                    )
                )
                progress = ProgressManager(contract)
            progress.ensure_contract(contract)
            prepared_input = replace(
                task_input,
                selected_ids=(tuple(selected_ids) if selected_ids is not None else None),
                operation_target_ids=tuple(target_ids),
            )
            if action in {"retranslate", "selected_retranslate"}:
                existing = dict(prepared_input.existing_translations)
                for sub_id in target_ids:
                    existing.pop(sub_id, None)
                prepared_input = replace(prepared_input, existing_translations=existing)
            elif continuing:
                merged_context = dict(prepared_input.existing_translations)
                merged_context.update(progress.get_all_translations())
                prepared_input = replace(prepared_input, existing_translations=merged_context)
            self._prepared_inputs[document_id] = prepared_input
            self._snapshots[document_id] = snapshot
            process_revision = self._current_process_revision(document_id, payload, document)
            binding = PersistentOperationBinding(
                document_id=document_id,
                operation_id=operation_id,
                generation=generation,
                run_id=str(snapshot.run_id),
                document_revision=process_revision,
            )
            bindings.append(binding)
            if not run_enabled:
                with self._lock:
                    self._active_bindings[document_id] = binding
                    self._progress[document_id] = progress
                    self._run_enabled[document_id] = False
                continue

            old_payload = payload
            candidate = copy.deepcopy(payload)
            candidate["document_revision"] = max(
                int(candidate["document_revision"]), process_revision
            )
            candidate["updated_at"] = time.time()
            candidate["write_sequence"] += 1
            operation = {
                "operation_id": operation_id,
                "generation": generation,
                "action": action,
                "state": DocumentStatus.PREPARING.value,
                "target_ids": target_ids,
                "selected_ids": selected_ids,
                "whole_document": selected_ids is None,
                "input_digest": _digest_input(task_input),
                "progress_contract_version": 5,
                "contract": contract,
                "batch_plan": (old_operation["batch_plan"] if continuing else
                               _make_batch_plan(task_input, snapshot)),
                "completed_batches": progress.completed_batches,
                "partial_success": {
                    str(key): value for key, value in progress.get_all_translations().items()
                },
                "per_id_sequence": progress.to_state().get("per_id_sequence", {}),
                "failed_ids": [],
                "missing_ids": [sub_id for sub_id in target_ids if not _has_real_translation(
                    progress.get_all_translations().get(sub_id)
                )],
                "pause_reason": "",
                "last_error": "",
                "pending_summary": f"{len(target_ids) - len(progress.get_all_translations())}/{len(target_ids)} 条待译",
                "progress_state": progress.to_state(),
            }
            candidate["operation"] = operation
            candidate = encode_document(candidate)
            old_entry = copy.deepcopy(self._entries.get(document_id))
            with self._lock:
                self._records[document_id] = candidate
                self._entries[document_id] = self._entry_from_payload(candidate, visible=True)
                self._entries[document_id]["status"] = DocumentStatus.PREPARING.value
                self._entries[document_id]["operation_pending"] = True
                self._catalog["documents"] = list(self._entries.values())
                self._catalog["catalog_revision"] += 1
            try:
                # Catalog first: if it fails, the old authoritative document body
                # and operation remain untouched. The body must also publish before
                # the caller is allowed to start the first API request.
                self._write_catalog(self._catalog)
                self._store.write_document(candidate)
            except Exception as error:
                with self._lock:
                    self._records[document_id] = old_payload
                    if old_entry is not None:
                        self._entries[document_id] = old_entry
                    self._catalog["documents"] = list(self._entries.values())
                    self._catalog["catalog_revision"] += 1
                try:
                    self._write_catalog(self._catalog)
                except Exception:
                    pass
                self._mark_save_failed(document_id, error)
                self._failed_tasks[document_id] = lambda: self._prepare_operations_impl(
                    tuple(document_ids), copy.deepcopy(inputs), snapshot, action, frozen_documents)
                raise
            with self._lock:
                self._records[document_id] = candidate
                self._active_bindings[document_id] = binding
                self._progress[document_id] = progress
                self._run_enabled[document_id] = True
                self._sinks[document_id] = _BoundCheckpointSink(self, binding, progress)
            self.document_saved.emit(document_id, candidate["translations"]["display"].__len__())
        return tuple(bindings)

    def _inputs_by_id(self, document_ids, inputs) -> dict[str, TranslationInput]:
        ids = tuple(validate_document_id(value) for value in document_ids)
        if isinstance(inputs, Mapping):
            result = {}
            for key, value in inputs.items():
                if key in ids:
                    result[str(key)] = value
                    continue
                doc_id = self.document_id_for_path(str(key))
                if doc_id:
                    result[doc_id] = value
            if len(result) == len(ids):
                return result
            values = list(inputs.values())
        else:
            values = list(inputs or ())
        return {
            document_id: values[index]
            for index, document_id in enumerate(ids)
            if index < len(values)
        }

    def _current_process_revision(self, document_id, payload, document) -> int:
        if self.document_manager is not None:
            revision = self.document_manager.revision(document.path)
            if revision is not None:
                return int(revision)
        with self._lock:
            revision = self._process_revisions.get(document_id)
            if revision is None:
                revision = max(1, int(payload["document_revision"]))
                self._process_revisions[document_id] = revision
            return revision

    # -- checkpoint commit and operation completion -----------------------
    def _validate_binding(
        self,
        binding: PersistentOperationBinding,
        expected: PersistentOperationBinding,
        *, allow_pending: bool = False,
    ) -> None:
        if binding != expected:
            raise StaleOperationError("checkpoint binding does not match this sink")
        with self._lock:
            active = self._active_bindings.get(binding.document_id)
            if active != binding:
                raise StaleOperationError("checkpoint belongs to an inactive operation")
            if binding.document_id in self._pending_forget and not allow_pending:
                raise StaleOperationError("document is pending removal")
            payload = self._records.get(binding.document_id)
            if payload is not None:
                op = payload["operation"]
                if (
                    op["operation_id"] != binding.operation_id
                    or op["generation"] != binding.generation
                ) and self._run_enabled.get(binding.document_id, True):
                    raise StaleOperationError("operation generation has changed")
                current_revision = self._process_revisions.get(binding.document_id)
                if current_revision is not None and current_revision != binding.document_revision:
                    raise StaleOperationError("document revision has changed")

    def _commit_chunk_impl(
        self,
        binding: PersistentOperationBinding,
        delta: Mapping[int, str],
        *,
        batch_index: Optional[int],
        sub_batch_id: Optional[str],
        target_ids: tuple[int, ...],
        completed: bool,
        error_summary: str,
        progress_state: dict[str, Any],
    ) -> CheckpointReceipt:
        self._validate_binding(binding, binding, allow_pending=True)
        document_id = binding.document_id
        if not self._run_enabled.get(document_id, True):
            return CheckpointReceipt(document_id, 0, 0, saved=False)
        if document_id in self._save_errors:
            raise SessionStoreError(self._save_errors[document_id])
        pending = self._pending_delta.setdefault(document_id, {})
        for key, value in delta.items():
            if value is not None:
                pending[int(key)] = str(value)
        with self._lock:
            payload = copy.deepcopy(self._records.get(document_id))
        if payload is None:
            payload = self._store.read_document(document_id)
        candidate = copy.deepcopy(payload)
        cue_ids = {cue["id"] for cue in candidate["subtitles"]["cues"]}
        raw_map = {int(key): value for key, value in candidate["translations"]["raw"].items()}
        display_map = {int(key): value for key, value in candidate["translations"]["display"].items()}
        for sub_id, raw_text in pending.items():
            if sub_id not in cue_ids:
                raise StaleOperationError(f"checkpoint references deleted subtitle ID {sub_id}")
            raw_map[sub_id] = raw_text
            display_map[sub_id] = _format_display(raw_text, getattr(self, "_snapshots", {}).get(document_id))
        candidate["translations"]["raw"] = {str(key): value for key, value in raw_map.items()}
        candidate["translations"]["display"] = {str(key): value for key, value in display_map.items()}
        candidate["updated_at"] = time.time()
        candidate["write_sequence"] += 1
        operation = candidate["operation"]
        operation["state"] = DocumentStatus.RUNNING.value
        operation["progress_state"] = progress_state
        operation["completed_batches"] = [
            int(key) for key, record in progress_state["batches"].items()
            if record["completed"]
        ]
        operation["partial_success"] = {
            str(key): value
            for key, value in _progress_translations(progress_state).items()
        }
        operation["per_id_sequence"] = dict(progress_state.get("per_id_sequence", {}))
        operation["missing_ids"] = [
            int(item) for item in operation["target_ids"]
            if not _has_real_translation(operation["partial_success"].get(str(item)))
        ]
        operation["failed_ids"] = list(operation["missing_ids"])
        operation["pending_summary"] = (
            f"{len(operation['missing_ids'])}/{len(operation['target_ids'])} 条待译"
        )
        operation["last_error"] = str(error_summary or "")
        if any(_has_real_translation(value) for value in pending.values()):
            self._record_translation_provenance(candidate, payload, binding)
        candidate = encode_document(candidate)
        try:
            self._store.write_document(candidate)
            with self._lock:
                self._records[document_id] = candidate
                self._entries[document_id] = self._entry_from_payload(
                    candidate,
                    visible=self._entries.get(document_id, {}).get("visible", True),
                )
                self._catalog["documents"] = list(self._entries.values())
                self._catalog["catalog_revision"] += 1
            self._write_catalog(self._catalog)
        except Exception as exc:
            self._mark_save_failed(document_id, exc)
            self._failed_tasks[document_id] = lambda candidate=copy.deepcopy(candidate): self._retry_checkpoint_payload(candidate, False)
            raise
        for sub_id, value in list(pending.items()):
            if raw_map.get(sub_id) == value:
                pending.pop(sub_id, None)
        if not pending:
            self._pending_delta.pop(document_id, None)
        self._save_errors.pop(document_id, None)
        saved_count = _real_translation_count(candidate["translations"]["display"])
        self.document_saved.emit(document_id, saved_count)
        return CheckpointReceipt(document_id, candidate["write_sequence"], saved_count)

    def _finish_operation_impl(
        self,
        binding: PersistentOperationBinding,
        *,
        status: str,
        missing_ids: tuple[int, ...],
        error_summary: str,
        pause_reason: str,
        progress_state: dict[str, Any],
    ) -> CheckpointReceipt:
        self._validate_binding(binding, binding, allow_pending=True)
        document_id = binding.document_id
        if not self._run_enabled.get(document_id, True):
            with self._lock:
                self._active_bindings.pop(document_id, None)
            self._apply_pending_forget(document_id)
            return CheckpointReceipt(document_id, 0, 0, saved=False)
        payload = copy.deepcopy(self._records.get(document_id))
        if payload is None:
            payload = self._store.read_document(document_id)
        candidate = copy.deepcopy(payload)
        operation = candidate["operation"]
        for sub_id, raw in self._pending_delta.get(document_id, {}).items():
            candidate["translations"]["raw"][str(sub_id)] = raw
            candidate["translations"]["display"][str(sub_id)] = _format_display(raw, self._snapshots.get(document_id))
        operation["state"] = _normalize_operation_status(status, missing_ids)
        operation["pause_reason"] = str(pause_reason or "")
        operation["last_error"] = str(error_summary or "")
        operation["progress_state"] = progress_state
        operation["completed_batches"] = [
            int(key) for key, record in progress_state["batches"].items()
            if record["completed"]
        ]
        operation["partial_success"] = {
            str(key): value for key, value in _progress_translations(progress_state).items()
        }
        operation["per_id_sequence"] = dict(progress_state.get("per_id_sequence", {}))
        operation["missing_ids"] = sorted(set(int(value) for value in missing_ids))
        operation["failed_ids"] = list(operation["missing_ids"])
        operation["pending_summary"] = (
            f"{len(operation['missing_ids'])}/{len(operation['target_ids'])} 条待译"
            if operation["missing_ids"]
            else ""
        )
        if any(_has_real_translation(value) for value in self._pending_delta.get(document_id, {}).values()):
            self._record_translation_provenance(candidate, payload, binding)
        candidate["updated_at"] = time.time()
        candidate["write_sequence"] += 1
        candidate = encode_document(candidate)
        try:
            self._store.write_document(candidate)
            with self._lock:
                self._records[document_id] = candidate
                self._entries[document_id] = self._entry_from_payload(
                    candidate,
                    visible=self._entries.get(document_id, {}).get("visible", True),
                )
                self._catalog["documents"] = list(self._entries.values())
                self._catalog["catalog_revision"] += 1
            self._write_catalog(self._catalog)
        except Exception as exc:
            self._mark_save_failed(document_id, exc)
            self._failed_tasks[document_id] = lambda candidate=copy.deepcopy(candidate): self._retry_checkpoint_payload(candidate, True)
            raise
        with self._lock:
            self._active_bindings.pop(document_id, None)
            self._sinks.pop(document_id, None)
        saved_count = _real_translation_count(candidate["translations"]["display"])
        self.document_saved.emit(document_id, saved_count)
        self._apply_pending_forget(document_id)
        return CheckpointReceipt(document_id, candidate["write_sequence"], saved_count)

    # -- user-facing catalog mutations ------------------------------------
    def _update_document_impl(
        self, document_id: str, document: SubtitleDocument, reason: str, *, persist: bool = True
    ) -> None:
        with self._lock:
            previous = copy.deepcopy(self._records.get(document_id))
        if previous is None:
            previous = self._store.read_document(document_id)
        payload = self._payload_from_document(
            document_id,
            document,
            origin=previous["source"]["origin"],
            base=previous,
        )
        if payload["subtitles"]["timeline_digest"] != previous["subtitles"]["timeline_digest"]:
            payload["document_revision"] = max(
                payload["document_revision"], previous["document_revision"] + 1
            )
            if payload["operation"]["state"] not in {"", DocumentStatus.COMPLETED.value}:
                payload["operation"]["state"] = DocumentStatus.PAUSED.value
                payload["operation"]["pause_reason"] = "document_edited"
        payload["updated_at"] = time.time()
        payload["write_sequence"] = previous["write_sequence"] + 1
        payload = encode_document(payload)
        if persist:
            self._store.write_document(payload)
        with self._lock:
            self._records[document_id] = payload
            self._entries[document_id] = self._entry_from_payload(
                payload, visible=self._entries.get(document_id, {}).get("visible", True)
            )
            self._catalog["documents"] = list(self._entries.values())
            self._catalog["catalog_revision"] += 1
        if persist:
            self._write_catalog(self._catalog)
            self.document_saved.emit(document_id, _real_translation_count(payload["translations"]["display"]))
        self.catalog_changed.emit()

    def _set_media_refs_impl(self, document_id: str, refs: Mapping[str, Any], *, persist: bool = True) -> None:
        payload = copy.deepcopy(self._records.get(document_id))
        if payload is None:
            payload = self._store.read_document(document_id)
        candidate = copy.deepcopy(payload)
        candidate["media_refs"] = dict(refs)
        candidate["updated_at"] = time.time()
        candidate["write_sequence"] += 1
        candidate = encode_document(candidate)
        if persist:
            self._store.write_document(candidate)
        with self._lock:
            self._records[document_id] = candidate
            self._entries[document_id] = self._entry_from_payload(
                candidate, visible=self._entries.get(document_id, {}).get("visible", True)
            )
            self._catalog["documents"] = list(self._entries.values())
            self._catalog["catalog_revision"] += 1
        if persist:
            self._write_catalog(self._catalog)

    def _relocate_documents_impl(self, moves: Mapping[str, str]) -> None:
        for document_id, payload in list(self._records.items()):
            old_key = _path_key(payload["source"]["source_path"])
            new_path = moves.get(old_key)
            if not new_path:
                continue
            candidate = copy.deepcopy(payload)
            aliases = candidate["source"]["path_aliases"]
            if candidate["source"]["source_path"] and candidate["source"]["source_path"] not in aliases:
                aliases.append(candidate["source"]["source_path"])
            candidate["source"]["source_path"] = new_path
            candidate["source"]["source_missing"] = False
            candidate["source"]["source_changed"] = False
            candidate["source"]["source_conflict"] = False
            candidate["document_revision"] += 1
            candidate["updated_at"] = time.time()
            candidate["write_sequence"] += 1
            candidate = encode_document(candidate)
            self._store.write_document(candidate)
            self._records[document_id] = candidate
            self._path_ids.pop(old_key, None)
            self._path_ids[_path_key(new_path)] = document_id
            self._entries[document_id] = self._entry_from_payload(
                candidate, visible=self._entries.get(document_id, {}).get("visible", True)
            )
        if self._entries:
            self._catalog["documents"] = list(self._entries.values())
            self._catalog["catalog_revision"] += 1
            self._write_catalog(self._catalog)
        self._callback_ready.emit(lambda _value: self._publish_relocations(moves), None)

    def _publish_relocations(self, moves):
        if self.document_manager is not None:
            actual = {path: moves[_path_key(path)] for path in self.document_manager.paths()
                      if _path_key(path) in moves}
            self.document_manager.relocate_paths(actual)
        else:
            for document in self._documents.values():
                document.path = moves.get(_path_key(document.path), document.path)
        self.catalog_changed.emit()

    def _forget_documents_impl(
        self, document_ids: Sequence[str], delete_checkpoint: bool
    ) -> None:
        for document_id in document_ids:
            document_id = validate_document_id(document_id)
            entry = self._entries.get(document_id)
            if document_id in self._ephemeral_ids:
                if delete_checkpoint:
                    with self._lock:
                        self._entries.pop(document_id, None)
                        self._records.pop(document_id, None)
                        document = self._documents.pop(document_id, None)
                        if document is not None:
                            self._object_ids.pop(id(document), None)
                        self._path_ids = {key: value for key, value in self._path_ids.items() if value != document_id}
                        self._ephemeral_ids.discard(document_id)
                    self._callback_ready.emit(lambda _value, value=document_id: self._publish_removal(value), None)
                elif entry is not None:
                    entry["visible"] = False
                    entry["status"] = DocumentStatus.HIDDEN.value
                continue
            if entry is None:
                if delete_checkpoint:
                    self._tombstone_and_delete(document_id)
                continue
            if delete_checkpoint:
                self._tombstone_and_delete(document_id)
            else:
                with self._lock:
                    hidden_entry = copy.deepcopy(self._entries[document_id])
                    hidden_entry["visible"] = False
                    hidden_entry["status"] = DocumentStatus.HIDDEN.value
                    candidate = copy.deepcopy(self._catalog)
                    candidate["documents"] = [
                        hidden_entry if current_id == document_id else copy.deepcopy(current)
                        for current_id, current in self._entries.items()
                    ]
                    candidate["catalog_revision"] += 1
                    if candidate.get("active_document_id") == document_id:
                        candidate["active_document_id"] = None
                # Visibility and selection change only after durable catalog publication.
                self._write_catalog(candidate)
                with self._lock:
                    current = self._entries.get(document_id)
                    if current is not None:
                        current["visible"] = False
                        current["status"] = DocumentStatus.HIDDEN.value
                    self._catalog["documents"] = list(self._entries.values())
                    self._catalog["catalog_revision"] = max(
                        self._catalog["catalog_revision"], candidate["catalog_revision"]
                    )
                    # GUI selection and unrelated imports may change during disk I/O.
                    if self._catalog.get("active_document_id") == document_id:
                        self._catalog["active_document_id"] = None
        self.catalog_changed.emit()

    def _tombstone_and_delete(self, document_id: str) -> None:
        catalog = copy.deepcopy(self._catalog)
        next_revision = int(catalog["catalog_revision"]) + 1
        if not any(item["document_id"] == document_id for item in catalog["tombstones"]):
            catalog["tombstones"].append(
                {
                    "document_id": document_id,
                    "deletion_revision": next_revision,
                    "deleted_at": time.time(),
                }
            )
        catalog["documents"] = [
            item for item in catalog["documents"] if item["document_id"] != document_id
        ]
        if catalog.get("active_document_id") == document_id:
            catalog["active_document_id"] = None
        catalog["catalog_revision"] = next_revision
        # This publish is the deletion's commit point. Only then may UUID-owned
        # cache data be removed; source and export files are never considered.
        self._write_catalog(catalog)
        with self._lock:
            self._catalog = catalog
            self._entries.pop(document_id, None)
            self._records.pop(document_id, None)
            document = self._documents.pop(document_id, None)
            if document is not None:
                self._object_ids.pop(id(document), None)
            self._progress.pop(document_id, None)
            self._pending_delta.pop(document_id, None)
            self._path_ids = {
                path: current for path, current in self._path_ids.items() if current != document_id
            }
        self._store.delete_document_files(document_id)
        self._callback_ready.emit(lambda _value: self._publish_removal(document_id), None)

    def _publish_removal(self, document_id):
        if self.document_manager is not None:
            path = self.document_manager.path_for_document_id(document_id)
            if path:
                self.document_manager.remove_paths({path})

    def _restore_hidden_impl(self, document_ids: Sequence[str]) -> None:
        tombstones = {entry["document_id"] for entry in self._catalog["tombstones"]}
        candidate_entries = copy.deepcopy(self._entries)
        for document_id in document_ids:
            if document_id in tombstones:
                continue
            entry = candidate_entries.get(document_id)
            if entry is None:
                continue
            entry["visible"] = True
            if entry["status"] == DocumentStatus.HIDDEN.value:
                entry["status"] = DocumentStatus.PAUSED.value if entry["operation_pending"] else DocumentStatus.IDLE.value
        candidate = copy.deepcopy(self._catalog)
        candidate["documents"] = list(candidate_entries.values())
        candidate["catalog_revision"] += 1
        self._write_catalog(candidate, register_ids=document_ids)
        with self._lock:
            self._entries = candidate_entries
            self._catalog = candidate
            self._unregistered_ids.difference_update(document_ids)
        self.catalog_changed.emit()

    # -- retry and flush ---------------------------------------------------
    def _retry_checkpoint_payload(self, candidate, finalize):
        document_id = candidate["document_id"]
        self._store.write_document(candidate)
        self._refresh_entry(document_id, candidate)
        self._persist_catalog_impl()
        self._pending_delta.pop(document_id, None)
        if finalize:
            self._active_bindings.pop(document_id, None)
            self._sinks.pop(document_id, None)
        self.document_saved.emit(document_id, _real_translation_count(candidate["translations"]["display"]))

    def _retry_pending_impl(
        self, document_id: Optional[str]
    ) -> tuple[CheckpointReceipt, ...]:
        for key, task in tuple(self._failed_tasks.items()):
            if document_id is None or document_id == key:
                self._save_errors.pop(key, None)
                try:
                    task()
                except Exception as error:
                    self._mark_save_failed(key, error)
                    raise
                self._failed_tasks.pop(key, None)
                self._save_errors.pop(key, None)
                self._apply_pending_forget(key)
        ids = (
            (document_id,)
            if document_id is not None
            else tuple(self._pending_delta)
        )
        receipts = []
        for current_id in ids:
            delta = self._pending_delta.get(current_id)
            if not delta:
                continue
            payload = copy.deepcopy(self._records.get(current_id))
            if payload is None:
                payload = self._store.read_document(current_id)
            progress = self._progress.get(current_id)
            if progress is None:
                progress = ProgressManager.from_state(payload["operation"]["progress_state"])
                self._progress[current_id] = progress
            operation = payload["operation"]
            binding = self._active_bindings.get(current_id)
            if binding is None:
                binding = PersistentOperationBinding(
                    current_id,
                    operation["operation_id"],
                    max(1, operation["generation"]),
                    uuid.uuid4().hex,
                    self._process_revisions.get(current_id, payload["document_revision"]),
                )
                self._active_bindings[current_id] = binding
                self._run_enabled[current_id] = True
            receipts.append(
                self._commit_chunk_impl(
                    binding,
                    delta,
                    batch_index=None,
                    sub_batch_id="local_retry",
                    target_ids=tuple(operation["target_ids"]),
                    completed=False,
                    error_summary="",
                    progress_state=progress.to_state(),
                )
            )
            self._save_errors.pop(current_id, None)
        return tuple(receipts)

    def _flush_impl(self) -> None:
        errors = dict(self._save_errors)
        if errors:
            raise SessionStoreError("; ".join(f"{key}: {value}" for key, value in errors.items()))
        if self._store.write_blocked:
            raise SessionWriteBlocked("translation session store is write-blocked")
        return None

    def _write_catalog(self, catalog, *, register_ids=()):
        payload = copy.deepcopy(catalog)
        excluded = self._ephemeral_ids | (self._unregistered_ids - set(register_ids))
        payload["documents"] = [entry for entry in payload["documents"]
                                if entry["document_id"] not in excluded]
        if payload.get("active_document_id") in excluded:
            payload["active_document_id"] = None
        for entry in payload["documents"]:
            for key in ("target_ids", "selected_ids", "whole_document"):
                entry.pop(key, None)
        return self._store.write_catalog(payload)

    def _persist_catalog_impl(self) -> None:
        self._catalog["documents"] = list(self._entries.values())
        self._catalog["catalog_revision"] += 1
        self._write_catalog(self._catalog)
        self.catalog_changed.emit()

    # -- record encoding and status views ---------------------------------
    def _record_translation_provenance(self, candidate, previous, binding):
        snapshot = self._snapshots.get(binding.document_id)
        if snapshot is None:
            return
        translations = candidate["translations"]
        old = previous["translations"]
        committed_ids = set(candidate["operation"]["partial_success"])
        retained_ids = {key for key, value in old["raw"].items()
                        if _has_real_translation(value)} - committed_ids
        current = snapshot.semantic_fingerprint
        fingerprints = list(old["config_fingerprints"])
        if old["translation_fingerprint"]:
            fingerprints.append(old["translation_fingerprint"])
        if not retained_ids:
            fingerprints = [current]
        else:
            fingerprints.append(current)
        translations["config_fingerprints"] = list(dict.fromkeys(fingerprints))
        translations["translation_fingerprint"] = current
        translations["mixed_source"] = bool(retained_ids and
            (old["mixed_source"] or not old["translation_fingerprint"] or
             any(value != current for value in fingerprints)))
        translations["source_lang"] = str(snapshot.translate_config.source_lang or "")
        translations["target_lang"] = str(snapshot.translate_config.target_lang or "")
        translations["provider"] = str(getattr(snapshot.api_config, "provider", "") or "")
        translations["model"] = str(snapshot.api_config.model or "")

    def _payload_from_document(
        self,
        document_id: str,
        document: SubtitleDocument,
        *,
        origin: str,
        base: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        work = document.export_work_state()
        cues = list(work["cues"])
        old_source = copy.deepcopy((base or {}).get("source", {}))
        old_translations = copy.deepcopy((base or {}).get("translations", {}))
        old_operation = copy.deepcopy((base or {}).get("operation", {}))
        cue_ids = {cue["id"] for cue in cues}
        old_digest = (base or {}).get("subtitles", {}).get("timeline_digest")
        if (old_digest and old_digest != timeline_digest(cues)) or not set(old_operation.get("target_ids", ())).issubset(cue_ids):
            old_operation = {"generation": int(old_operation.get("generation", 0))}
        old_export = copy.deepcopy((base or {}).get("export_state", {}))
        old_media = copy.deepcopy((base or {}).get("media_refs", {}))
        source_path = str(work.get("path") or document.path or "")
        return encode_document(
            {
                "version": 1,
                "document_id": document_id,
                "document_revision": int((base or {}).get("document_revision", 1)),
                "write_sequence": int((base or {}).get("write_sequence", 0)),
                "created_at": float((base or {}).get("created_at", time.time())),
                "updated_at": time.time(),
                "source": {
                    "document_id": document_id,
                    "source_path": source_path,
                    "size": old_source.get("size"),
                    "mtime_ns": old_source.get("mtime_ns"),
                    "sha256": old_source.get("sha256", ""),
                    "path_aliases": list(old_source.get("path_aliases", [])),
                    "origin": origin,
                    "timeline_digest": timeline_digest(cues),
                    "source_missing": bool(old_source.get("source_missing", False)),
                    "source_changed": bool(old_source.get("source_changed", False)),
                    "source_conflict": bool(old_source.get("source_conflict", False)),
                },
                "subtitles": {
                    "cues": cues,
                    "structure_edited": bool(work.get("structure_edited", False)),
                    "applied_rules_identity": str(work.get("applied_rules_identity", "") or ""),
                    "diagnostics": list(work.get("diagnostics", [])),
                    "timeline_digest": timeline_digest(cues),
                },
                "translations": {
                    "raw": dict(work.get("raw_translations", {})),
                    "display": dict(work.get("translations", {})),
                    "translation_fingerprint": str(
                        old_translations.get("translation_fingerprint", "") if base is not None
                        else work.get("translation_fingerprint", "")
                    ),
                    "config_fingerprints": list(old_translations.get("config_fingerprints", [])),
                    "mixed_source": bool(old_translations.get("mixed_source", False)),
                    "source_lang": old_translations.get("source_lang", ""),
                    "target_lang": old_translations.get("target_lang", ""),
                    "provider": old_translations.get("provider", ""),
                    "model": old_translations.get("model", ""),
                },
                "operation": old_operation,
                "export_state": old_export or {"status": "none", "committed_paths": [], "output_policy": {}},
                "media_refs": old_media or {
                    "source_video_path": "",
                    "submission_record_id": "",
                    "video_link_state": "pending",
                    "last_media_size": None,
                    "last_media_mtime_ns": None,
                },
            }
        )

    def _capture_source_identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        candidate = copy.deepcopy(payload)
        source_path = candidate["source"]["source_path"]
        try:
            path = Path(source_path)
            stat = path.stat()
            digest = _sha256_file(path)
        except OSError:
            candidate["source"]["size"] = None
            candidate["source"]["mtime_ns"] = None
            candidate["source"]["sha256"] = ""
            candidate["source"]["source_missing"] = True
            candidate["source"]["source_changed"] = False
            candidate["source"]["source_conflict"] = True
        else:
            candidate["source"]["size"] = stat.st_size
            candidate["source"]["mtime_ns"] = stat.st_mtime_ns
            candidate["source"]["sha256"] = digest
            candidate["source"]["source_missing"] = False
            candidate["source"]["source_changed"] = False
            candidate["source"]["source_conflict"] = False
        return encode_document(candidate)

    def _refresh_source_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        candidate = copy.deepcopy(payload)
        source = candidate["source"]
        document_id = candidate["document_id"]
        path = Path(source["source_path"]) if source["source_path"] else None
        if path is None or not path.is_file():
            source["source_missing"] = True
            source["source_changed"] = False
            source["source_conflict"] = True
            self._record_checked_source_identity(document_id, (source["source_path"], "missing", ""))
            return encode_document(candidate)
        try:
            stat = path.stat()
            digest = _sha256_file(path)
        except OSError:
            source["source_missing"] = True
            source["source_changed"] = False
            source["source_conflict"] = True
            self._record_checked_source_identity(document_id, (source["source_path"], "unreadable", ""))
        else:
            changed = source["sha256"] != digest
            source["source_missing"] = False
            source["source_changed"] = changed
            source["source_conflict"] = changed
            self._record_checked_source_identity(document_id, (source["source_path"], "present", digest))
        return encode_document(candidate)

    def _record_checked_source_identity(self, document_id, identity) -> None:
        with self._lock:
            if self._checked_source_identities.get(document_id) != identity:
                self._source_check_tokens[document_id] = uuid.uuid4().hex
            self._checked_source_identities[document_id] = identity

    def _entry_from_payload(
        self, payload: Mapping[str, Any], *, visible: bool
    ) -> dict[str, Any]:
        source = payload["source"]
        subtitles = payload["subtitles"]
        translations = payload["translations"]
        operation = payload["operation"]
        media = payload["media_refs"]
        total = len(subtitles["cues"])
        translated = _real_translation_count(translations["display"])
        saved = translated
        status = operation["state"] or (
            DocumentStatus.COMPLETED.value if total and translated == total else DocumentStatus.IDLE.value
        )
        binding = self._active_bindings.get(payload["document_id"])
        live_operation = bool(
            binding is not None
            and (binding.operation_id, binding.generation)
            == (operation["operation_id"], operation["generation"])
        )
        if status in {
            DocumentStatus.QUEUED.value,
            DocumentStatus.PREPARING.value,
            DocumentStatus.RUNNING.value,
            DocumentStatus.STOP_REQUESTED.value,
            DocumentStatus.DRAINING.value,
        } and not live_operation:
            # Only a previous process's unfinished operation is paused on
            # restore. Checkpoints and metadata refreshes of a live run must
            # preserve its running state.
            status = DocumentStatus.PAUSED.value
        if not visible:
            status = DocumentStatus.HIDDEN.value
        if source["source_missing"]:
            status = DocumentStatus.SOURCE_MISSING.value
        elif source["source_conflict"]:
            status = DocumentStatus.SOURCE_CHANGED.value
        if operation["state"] == DocumentStatus.SAVE_FAILED.value:
            status = DocumentStatus.SAVE_FAILED.value
        pending_states = {
            DocumentStatus.QUEUED.value,
            DocumentStatus.PREPARING.value,
            DocumentStatus.RUNNING.value,
            DocumentStatus.STOP_REQUESTED.value,
            DocumentStatus.DRAINING.value,
            DocumentStatus.PAUSED.value,
            DocumentStatus.INCOMPLETE.value,
            DocumentStatus.FAILED.value,
            DocumentStatus.SAVE_FAILED.value,
        }
        return {
            "document_id": payload["document_id"],
            "name": Path(source["source_path"]).name if source["source_path"] else "未命名字幕",
            "source_path": source["source_path"],
            "origin": source["origin"],
            "visible": bool(visible),
            "updated_at": payload["updated_at"],
            "status": status,
            "translated_count": translated,
            "total_count": total,
            "untranslated_count": max(0, total - translated),
            "saved_count": saved,
            "last_error": operation["last_error"],
            "document_revision": payload["document_revision"],
            "source_sha256": source["sha256"],
            "timeline_digest": subtitles["timeline_digest"],
            "source_conflict": source["source_conflict"],
            "source_missing": source["source_missing"],
            "source_changed": source["source_changed"],
            "operation_pending": operation["state"] in pending_states,
            "pending_operation_summary": operation["pending_summary"],
            "source_video_path": media["source_video_path"],
            "submission_record_id": media["submission_record_id"],
            "video_link_state": media["video_link_state"],
            "target_ids": tuple(operation["target_ids"]),
            "selected_ids": (
                tuple(operation["selected_ids"])
                if operation["selected_ids"] is not None
                else None
            ),
            "whole_document": bool(operation["whole_document"]),
        }

    def _initial_entry(self, document_id, document, origin):
        """Immediate GUI identity/counts; full encoding belongs to the writer."""
        total = len(document.subtitles)
        translated = _real_translation_count(document.translations)
        return {
            "document_id": document_id, "source_path": document.path,
            "name": Path(document.path).name if document.path else "未命名字幕",
            "origin": origin, "visible": True, "updated_at": time.time(),
            "status": DocumentStatus.IDLE.value, "translated_count": translated,
            "total_count": total, "untranslated_count": max(0, total - translated),
            "saved_count": 0, "last_error": "",
            "document_revision": self._process_revisions[document_id],
            "source_sha256": "", "timeline_digest": "", "source_conflict": False,
            "source_missing": False, "source_changed": False, "operation_pending": False,
            "pending_operation_summary": "", "source_video_path": "",
            "submission_record_id": "", "video_link_state": "pending",
            "target_ids": (), "selected_ids": None, "whole_document": True,
        }

    def _view_from_entry(self, entry: Mapping[str, Any]) -> TranslationDocumentView:
        export_state = self._records.get(entry["document_id"], {}).get("export_state", {})
        return TranslationDocumentView(
            document_id=entry["document_id"],
            path=entry["source_path"],
            name=entry["name"],
            origin=entry["origin"],
            status=entry["status"],
            translated_count=entry["translated_count"],
            total_count=entry["total_count"],
            untranslated_count=entry["untranslated_count"],
            saved_count=0 if entry["document_id"] in self._ephemeral_ids else entry["saved_count"],
            last_error=entry["last_error"],
            source_video_path=entry["source_video_path"],
            submission_record_id=entry["submission_record_id"],
            video_link_state=entry["video_link_state"],
            visible=entry["visible"],
            updated_at=entry["updated_at"],
            document_revision=entry["document_revision"],
            source_conflict=entry["source_conflict"],
            source_missing=entry["source_missing"],
            source_changed=entry["source_changed"],
            operation_pending=entry["operation_pending"],
            pending_operation_summary=("未登记缓存；" + entry["pending_operation_summary"]
                                       if entry["document_id"] in self._unregistered_ids
                                       else entry["pending_operation_summary"]),
            persistent=entry["document_id"] not in self._ephemeral_ids,
            target_ids=entry.get("target_ids", ()),
            selected_ids=entry.get("selected_ids"),
            whole_document=entry.get("whole_document", False),
            export_status=export_state.get("status", "none"),
            export_paths=tuple(export_state.get("committed_paths", ())),
            export_error=export_state.get("error_summary", ""),
            source_check_token=self._source_check_tokens.get(entry["document_id"], ""),
        )

    def _refresh_entry(self, document_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            visible = self._entries.get(document_id, {}).get("visible", True)
            self._records[document_id] = payload
            self._entries[document_id] = self._entry_from_payload(payload, visible=visible)

    def _mark_save_failed(self, document_id: str, error: BaseException) -> None:
        message = str(error)
        self._save_errors[document_id] = message
        self._last_error = message
        with self._lock:
            entry = self._entries.get(document_id)
            if entry is not None:
                entry["status"] = DocumentStatus.SAVE_FAILED.value
                entry["last_error"] = message
                entry["operation_pending"] = True
                entry["pending_operation_summary"] = "保存失败；重试保存后可继续"
        self.save_failed.emit(document_id, message)

    def _mark_catalog_error(self, error: BaseException) -> None:
        self._save_errors["catalog"] = str(error)
        self._last_error = str(error)
        self.save_failed.emit("", str(error))


def _document_work_state(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "path": payload["source"]["source_path"],
        "cues": payload["subtitles"]["cues"],
        "structure_edited": payload["subtitles"]["structure_edited"],
        "applied_rules_identity": payload["subtitles"]["applied_rules_identity"],
        "diagnostics": payload["subtitles"]["diagnostics"],
        "raw_translations": payload["translations"]["raw"],
        "translations": payload["translations"]["display"],
        "translation_fingerprint": payload["translations"]["translation_fingerprint"],
    }


def _path_key(path: str) -> str:
    if not path:
        return ""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _has_real_translation(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        from subforge_app.line_splitter import EMPTY_PLACEHOLDER

        return value != EMPTY_PLACEHOLDER
    except Exception:  # pragma: no cover
        return True


def _real_translation_count(values: Mapping[str, Any]) -> int:
    return sum(1 for value in values.values() if _has_real_translation(value))


def _digest_input(task_input: TranslationInput) -> str:
    digest = hashlib.sha256()
    for subtitle in task_input.subtitles:
        digest.update(str(subtitle.id).encode("ascii"))
        digest.update(b"\x1f")
        digest.update(subtitle.start.encode("utf-8"))
        digest.update(b"\x1f")
        digest.update(subtitle.end.encode("utf-8"))
        digest.update(b"\x1f")
        digest.update(subtitle.text.encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def _make_batch_plan(task_input: TranslationInput, snapshot: Any) -> list[list[int]]:
    from subforge_app.translator import split_batches, split_selected_batches

    selected = list(task_input.selected_ids) if task_input.selected_ids is not None else None
    batches = (
        split_selected_batches(list(task_input.subtitles), selected, snapshot.translate_config.batch)
        if selected is not None
        else split_batches(list(task_input.subtitles), snapshot.translate_config.batch)
    )
    return [[subtitle.id for subtitle in batch] for batch in batches]


def _progress_translations(state: Mapping[str, Any]) -> dict[int, str]:
    progress = ProgressManager.from_state(state)
    return progress.get_all_translations()


def _normalize_operation_status(status: str, missing_ids: Sequence[int]) -> str:
    if status in {DocumentStatus.PAUSED.value, "stopped", "user_paused"}:
        return DocumentStatus.PAUSED.value
    if status in {DocumentStatus.FAILED.value, "error"}:
        return DocumentStatus.FAILED.value
    if status == DocumentStatus.SAVE_FAILED.value:
        return DocumentStatus.SAVE_FAILED.value
    if status == DocumentStatus.COMPLETED.value or status == "success":
        return DocumentStatus.COMPLETED.value if not missing_ids else DocumentStatus.INCOMPLETE.value
    if status == DocumentStatus.INCOMPLETE.value:
        return DocumentStatus.INCOMPLETE.value
    return DocumentStatus.PAUSED.value if missing_ids else DocumentStatus.COMPLETED.value


def _format_display(raw_text: str, snapshot: Any) -> str:
    try:
        from subforge_app.line_splitter import format_translation_for_display

        if snapshot is None:
            return raw_text
        settings = snapshot.post_process
        return format_translation_for_display(
            raw_text,
            settings.preserve_model_linebreaks,
            settings.target_visual_chars,
            settings.hard_max_visual_chars,
        )
    except Exception:
        return raw_text
