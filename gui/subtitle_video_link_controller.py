"""Bounded local discovery with GUI-thread publication and durable references."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from uuid import uuid4
from PyQt5.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, pyqtSignal
from media_source.embedded_metadata import read_embedded_metadata_result
from subforge_app.subtitle_video_link import discover_subtitle_videos_batch_with_index, _pick, _inside, _reparse

DEFAULT_LINK_DISPATCHER_FACTORY = None


class _Signals(QObject):
    done = pyqtSignal(object, object)


class _Task(QRunnable):
    def __init__(self, operation, callback, signals):
        super().__init__()
        self.operation, self.callback, self.signals = operation, callback, signals

    def run(self):
        try:
            result = self.operation()
        except Exception as error:
            result = error
        self.signals.done.emit(self.callback, result)


@dataclass(frozen=True)
class VideoLinkView:
    state: str
    candidates: tuple = ()
    video_path: str = ""
    detail: str = ""


class SubtitleVideoLinkController(QObject):
    changed = pyqtSignal(str, object)

    def __init__(self, parent=None, *, document_manager, session_manager, upload_page, dispatcher=None):
        super().__init__(parent)
        self.documents, self.manager, self.page = document_manager, session_manager, upload_page
        if dispatcher is None and callable(DEFAULT_LINK_DISPATCHER_FACTORY):
            dispatcher = DEFAULT_LINK_DISPATCHER_FACTORY()
        self.dispatcher = dispatcher
        self._epoch, self._sequence = uuid4().hex, 0
        self._tokens, self._items, self._views = {}, {}, {}
        self._roots, self._indexes = OrderedDict(), OrderedDict()
        self._scan = None
        self._queue, self._probes = deque(), {}
        self._cache, self._missing = OrderedDict(), set()
        self._closing = False
        self._record_documents = {}
        self._removed_documents = set()
        removed = getattr(self.page, "video_record_removed", None)
        if removed is not None:
            removed.connect(self._record_removed)
        self._scan_pool, self._probe_pool = QThreadPool(self), QThreadPool(self)
        self._scan_pool.setMaxThreadCount(1)
        self._probe_pool.setMaxThreadCount(2)
        self._signals = _Signals(self)
        self._signals.done.connect(self._completed, Qt.QueuedConnection)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._pump)

    def _completed(self, callback, result):
        callback(result)

    def _dispatch(self, pool, operation, callback):
        if self.dispatcher is not None:
            self.dispatcher(operation, callback)
        else:
            pool.start(_Task(operation, callback, self._signals))

    def result_for(self, document_id):
        return self._views.get(document_id, VideoLinkView("pending"))

    def _valid(self, token):
        _epoch, doc_id, path, revision, _seq, _root = token
        return (not self._closing and self._tokens.get(doc_id) == token
                and self.documents.canonical_path(path) == path
                and self.documents.revision(path) == revision
                and self.documents.document_id_for_path(path) in {None, doc_id})

    def _emit(self, token, state, candidates=None, video_path="", detail=""):
        if self._valid(token):
            if candidates is None:
                previous = self._views.get(token[1])
                candidates = previous.candidates if previous is not None else ()
            view = VideoLinkView(state, tuple(candidates), video_path, detail)
            self._views[token[1]] = view
            self.changed.emit(token[1], view)

    def ensure_for_documents(self, items):
        if self._closing:
            return
        touched = set()
        for raw in items:
            item = dict(raw) if isinstance(raw, dict) else vars(raw).copy()
            path = self.documents.canonical_path(str(item.get("path") or item.get("subtitle_path") or ""))
            if not path:
                continue
            doc_id, revision = str(item["document_id"]), self.documents.revision(path)
            old = self._tokens.get(doc_id)
            if old and old[2:4] == (path, revision) and doc_id not in self._removed_documents:
                continue
            self._removed_documents.discard(doc_id)
            self.cancel_document(doc_id)
            self._sequence += 1
            root = str(Path(path).parent.resolve())
            token = (self._epoch, doc_id, path, revision, self._sequence, root)
            self._tokens[doc_id], self._items[doc_id] = token, item
            self._emit(token, "pending")
            automatic_sources = {"auto_discovered", "subtitle_auto_link", "automatic"}
            active_path = next((row for row in reversed(self.page.session.source_subtitle_links(path))
                if row.get("active") and row.get("kind") == "path"), None)
            explicit = str(item.get("source_video_path") or "")
            if active_path and active_path.get("source") in automatic_sources:
                # A discovered path is a previous result, not a producer input.
                # Re-scan its subtitle root so a moved or renamed file can be found.
                if root not in touched:
                    self._indexes.pop(root, None)
                    touched.add(root)
                self._roots.setdefault(root, []).append(token)
            elif active_path:
                self._queue.append((token, str(active_path.get("alias") or ""),
                    str(active_path.get("source") or "producer")))
            elif explicit:
                self._queue.append((token, explicit, "producer"))
            else:
                if root not in touched:
                    self._indexes.pop(root, None)
                    touched.add(root)
                self._roots.setdefault(root, []).append(token)
        self._timer.start(0)

    def _retry_stale(self, token):
        if (not self._closing and self._tokens.get(token[1]) == token
            and self.documents.canonical_path(token[2]) == token[2]
            and self.documents.document_id_for_path(token[2]) in {None, token[1]}
            and self.documents.revision(token[2]) != token[3]):
            self.retry_document(token[1])

    def retry_document(self, document_id):
        item = self._items.get(document_id)
        if item:
            self.cancel_document(document_id)
            self.ensure_for_documents([item])

    def choose_candidate(self, document_id, candidate_path):
        token, view = self._tokens.get(document_id), self._views.get(document_id)
        if (not token or not self._valid(token) or not view
            or not any(row.path == candidate_path for row in view.candidates)):
            return False
        self._sequence += 1
        replacement = (*token[:4], self._sequence, token[5])
        self._tokens[document_id] = replacement
        self._queue.append((replacement, candidate_path, "user_selected"))
        self._emit(replacement, "pending", video_path=candidate_path)
        self._timer.start(0)
        return True

    def cancel_document(self, document_id):
        self._tokens.pop(document_id, None)
        self._views.pop(document_id, None)
        self._missing.discard(document_id)
        for job in self._probes.values():
            job["waiters"] = [row for row in job["waiters"] if row[0][1] != document_id]
            if not job["waiters"]:
                job["cancel"].set()
        if self._scan and not any(self._valid(row) for row in self._scan["tokens"]):
            self._scan["cancel"].set()

    def _pump(self):
        if self._closing:
            return
        if self._scan is None and self._roots:
            root, tokens = self._roots.popitem(last=False)
            tokens = [token for token in tokens if self._valid(token)]
            if tokens:
                cancel = Event()
                self._scan = {"tokens": tokens, "cancel": cancel}
                paths = tuple(token[2] for token in tokens)
                self._dispatch(self._scan_pool,
                    lambda: discover_subtitle_videos_batch_with_index(paths, search_root=root, cancel_event=cancel),
                    lambda result: self._scan_finished(root, tokens, result))
        while len(self._probes) < 2 and self._queue:
            token, path, source = self._queue.popleft()
            if self._valid(token):
                if self._start_probe(token, path, source) is False:
                    break

    def _scan_finished(self, root, tokens, result):
        self._scan = None
        if not isinstance(result, Exception):
            results, index = result
            self._indexes[root] = index
            while len(self._indexes) > 8:
                self._indexes.popitem(last=False)
            pending = self._roots.pop(root, []) if not index.cancelled else []
            for token in pending:
                match = _pick(index, token[2])
                if match.state == "not_found" and not index.recursive:
                    self._roots.setdefault(root, []).append(token)
                else:
                    tokens.append(token)
                    results[token[2]] = match
            for token in tokens:
                if not self._valid(token):
                    self._retry_stale(token)
                    continue
                match = results.get(token[2])
                if match is None:
                    self._emit(token, "cancelled" if index.cancelled else "incomplete",
                        detail="video search was cancelled" if index.cancelled else "video search returned no result")
                    continue
                if match.state == "linked" and match.candidates:
                    self._emit(token, "pending", match.candidates,
                        video_path=match.candidates[0].path)
                    self._queue.append((token, match.candidates[0].path, "auto_discovered"))
                elif match.state == "linked":
                    self._emit(token, "incomplete", detail="video search returned no candidate")
                else:
                    errors = getattr(match, "errors", ())
                    detail = "; ".join(str(error) for error in errors if error)
                    if match.state in {"incomplete", "cancelled"} and not detail:
                        detail = "video search was cancelled" if match.state == "cancelled" else "video search was incomplete"
                    self._emit(token, match.state, match.candidates, detail=detail)
        else:
            for token in tokens:
                self._emit(token, "incomplete", detail=str(result))
        self._timer.start(0)

    @staticmethod
    def _safe_stat(path, root):
        root, candidate = Path(root).resolve(strict=True), Path(path)
        actual = candidate.resolve(strict=True)
        if not _inside(actual, root) or not actual.is_file():
            raise ValueError("video is outside subtitle directory")
        current = candidate
        while current != root:
            if _reparse(current)[0] or current == current.parent:
                raise ValueError("video crosses a linked path")
            current = current.parent
        info = actual.stat()
        return str(actual), info.st_size, info.st_mtime_ns

    def _start_probe(self, token, path, source):
        key = str(Path(path).absolute()).casefold()
        if key in self._probes:
            if self._probes[key]["cancel"].is_set():
                self._queue.appendleft((token, path, source))
                return False
            self._probes[key]["waiters"].append((token, source))
            return True
        record = self.page.session.find_by_path(path)
        if record is not None:
            self._record_documents.setdefault(record.record_id, set()).add(token[1])
        tool = str(self.page._resolved_ffmpeg_files().get("ffprobe.exe") or "")
        job = {"waiters": [(token, source)], "cancel": Event(),
               "record": (record.record_id, record.generation) if record else None}
        self._probes[key] = job
        cache = dict(self._cache)
        def operation():
            try:
                before = self._safe_stat(path, token[5])
                if job["cancel"].is_set():
                    return "cancelled", None, None
                cache_key = (*before, tool)
                result = cache.get(cache_key) or read_embedded_metadata_result(before[0], tool, 10.0, cancel_event=job["cancel"])
                if self._safe_stat(path, token[5]) != before:
                    return "changed", None, None
                return "result", cache_key, result
            except (OSError, ValueError):
                return "out_of_scope", None, None
        self._dispatch(self._probe_pool, operation, lambda result: self._probe_finished(key, job, result))

    def _probe_finished(self, key, job, response):
        self._probes.pop(key, None)
        status, cache_key, result = response if not isinstance(response, Exception) else ("failed", None, None)
        if result is not None and result.status in {"ok", "no_tags"}:
            self._cache[cache_key] = result
            while len(self._cache) > 64:
                self._cache.popitem(last=False)
        for token, source in job["waiters"]:
            if not self._valid(token):
                self._retry_stale(token)
                continue
            identity = job["record"]
            record = self.page.session.get(identity[0]) if identity else None
            if identity and (record is None or record.generation != identity[1]):
                self._emit(token, "pending")
            elif status == "out_of_scope":
                self._emit(token, "out_of_scope")
            elif status in {"cancelled", "changed"}:
                self._emit(token, "pending")
            elif result is None or result.status not in {"ok", "no_tags"}:
                if result and result.status == "missing_tool":
                    self._missing.add(token[1])
                if status == "result" and cache_key is not None and result is not None and result.status in {
                    "missing_tool", "timeout", "invalid_media", "invalid_json"
                }:
                    self._publish(token, source, cache_key, result, state="probe_failed", detail=result.status)
                else:
                    self._emit(token, "probe_failed", detail=result.status if result else "failed")
            else:
                self._publish(token, source, cache_key, result)
        self._timer.start(0)

    def _publish(self, token, source, cache_key, result, *, state="linked", detail=""):
        if not _inside(Path(cache_key[0]), Path(token[5])):
            self._emit(token, "out_of_scope")
            return
        if state == "probe_failed":
            record = self.page.record_local_source(cache_key[0], search_root=token[5])
        else:
            record = self.page.record_metadata(result.metadata, discover_media=False, request_missing_titles=False, activate=False)
        if record is None:
            self._emit(token, "pending")
            return
        record_id, generation = record.record_id, record.generation
        self.page.session.replace_source_subtitle_link(token[2], media_path=cache_key[0], source=source, submission_record_id=record_id)
        effective = [row for row in self.page.session.source_subtitle_links(token[2]) if row.get("active")]
        if not any(row.get("kind") == "record" and row.get("alias") == record_id for row in effective):
            self._emit(token, "pending", detail="existing source association is protected")
            return
        for other_id, document_ids in self._record_documents.items():
            if other_id != record_id:
                document_ids.discard(token[1])
        self._record_documents.setdefault(record_id, set()).add(token[1])
        self.page._mark_video_session_dirty()
        if state == "probe_failed":
            self._emit(token, state, video_path=cache_key[0], detail=detail)
        def saved(ok):
            if not self._valid(token):
                return
            current = self.page.session.get(record_id)
            if not ok or current is None or current.generation != generation:
                self._emit(token, "pending", detail="video session save failed")
                return
            self.manager.set_media_refs(token[1], source_video_path=cache_key[0], submission_record_id=record_id,
                video_link_state=state, last_media_size=cache_key[1], last_media_mtime_ns=cache_key[2])
            self._emit(token, state, video_path=cache_key[0], detail=detail)
        self.page.flush_video_session(saved)

    def _record_removed(self, record_id):
        affected = self._record_documents.pop(record_id, set())
        removal_tokens = {}
        for document_id in affected:
            item = self._items.get(document_id)
            if not item:
                continue
            item = dict(item)
            item["source_video_path"] = ""
            self._items[document_id] = item
            self.cancel_document(document_id)
            # Removal must not rediscover and recreate the same video. Keep a
            # fresh pending identity until an explicit retry or import.
            path = self.documents.canonical_path(str(item.get("path") or item.get("subtitle_path") or ""))
            if not path:
                continue
            self._sequence += 1
            token = (self._epoch, document_id, path, self.documents.revision(path),
                     self._sequence, str(Path(path).parent.resolve()))
            self._tokens[document_id] = removal_tokens[document_id] = token
            self._removed_documents.add(document_id)
            self._emit(token, "pending", detail="video record removed")
        def saved(ok):
            if ok:
                for document_id, token in removal_tokens.items():
                    if self._valid(token):
                        self.manager.set_media_refs(document_id, source_video_path="", submission_record_id="",
                            video_link_state="pending", last_media_size=None, last_media_mtime_ns=None)
        if affected:
            self.page.flush_video_session(saved)

    def refresh_component_paths(self, component_id):
        if component_id == "ffmpeg":
            self._cache.clear()
            pending, self._missing = tuple(self._missing), set()
            for document_id in pending:
                self.retry_document(document_id)

    def begin_closing(self):
        self._closing = True
        self._timer.stop()
        self._roots.clear()
        self._queue.clear()
        if self._scan:
            self._scan["cancel"].set()
        for job in self._probes.values():
            job["cancel"].set()

    def cancel_closing(self):
        self._closing = False
        pending = [dict(self._items[identity]) for identity in tuple(self._tokens)
            if self.result_for(identity).state != "linked" and identity in self._items
            and identity not in self._removed_documents]
        for item in pending:
            self.cancel_document(item["document_id"])
        self.ensure_for_documents(pending)
        self._timer.start(0)

    def shutdown(self):
        self.begin_closing()
        return self._scan is None and not self._probes
