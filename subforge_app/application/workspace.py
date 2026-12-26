"""Authoritative translation workspace backed by real SRT files.

Documents are the product's own ``SubtitleDocument`` (baseline/processed source,
raw/display translation, diagnostics). This layer adds what a remote front end
needs and the Qt widgets used to keep in their models:

* a stable string row identity (``<document_id>:<subtitle id>``); this front end
  offers no merge/delete, so subtitle ids never move during a session;
* a per-row revision for conflict checks that does not move when *other* rows
  change (a running translation must not make every manual edit a conflict);
* bounded undo/redo of manual translation edits;
* a private, versioned snapshot of the open documents (never the Qt session files).

Everything here runs on the host thread.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.subtitles.model import SubtitleDocument
from core.subtitles.postprocess import PostProcessSettings
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.line_splitter import EMPTY_PLACEHOLDER

from .documents import MAX_TEXT_BYTES, PAGE_BYTE_BUDGET, integer, text

logger = logging.getLogger(__name__)

MAX_DOCUMENTS = 200
MAX_SRT_FILE_BYTES = 32 * 1024 * 1024
MAX_ROWS_PER_DOCUMENT = 50_000
MAX_HISTORY = 200
MAX_HISTORY_BYTES = 8 * 1024 * 1024
MAX_IMPORT_PATHS = 100
SNAPSHOT_VERSION = 1
MAX_REMOVED_RECORDS = 20
MAX_REMOVED_ROWS = 200_000
MAX_STRUCTURE_ROWS = 5000


def file_signature(path: str) -> dict[str, Any] | None:
    """Identity of a source file: size, mtime and content hash (small SRT files only)."""
    import hashlib

    try:
        stat = Path(path).stat()
        if stat.st_size > MAX_SRT_FILE_BYTES:
            return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": ""}
        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": digest}
    except OSError:
        return None


def path_key(path: str) -> str:
    """Canonical, case-insensitive key of a file (Windows semantics)."""
    try:
        return str(Path(path).resolve()).lower()
    except OSError:
        return str(Path(path)).lower()


def canonical_path(path: str) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path))


@dataclass
class RowState:
    revision: int = 0
    #: ``source`` (nothing translated yet / restored), ``machine`` or ``manual``.
    provenance: str = "source"


@dataclass
class EditEntry:
    subtitle_id: int
    before_translation: str | None
    before_raw: str | None
    before_provenance: str
    after_translation: str
    after_raw: str
    size: int


@dataclass
class WorkspaceDocument:
    document_id: str
    title: str
    document: SubtitleDocument
    rows: dict[int, RowState] = field(default_factory=dict)
    revision: int = 0
    undo: deque = field(default_factory=deque)
    redo: deque = field(default_factory=deque)
    history_bytes: int = 0
    #: Run identity currently translating this document; ``None`` when idle.
    run_id: str | None = None
    last_export: dict[str, Any] | None = None
    last_error: str = ""
    #: Row revisions never start below this after a structure edit (merge/delete renumber the ids,
    #: so a stale revision from before the edit must never match a new row).
    floor: int = 0
    #: Identity of the source SRT when it was opened (size, mtime_ns, sha256); ``None`` when unknown.
    source_sig: dict[str, Any] | None = None
    #: ``ok`` / ``changed`` (the file differs from the saved work state) / ``missing`` / ``unknown``.
    source_state: str = "ok"
    #: Candidate/linked source video of this subtitle (see ``video_link``); host memory + snapshot.
    video_link: dict[str, Any] | None = None
    #: The private WinUI checkpoint binding; never a Qt session/document record.
    operation: dict[str, Any] | None = None

    @property
    def path(self) -> str:
        return self.document.path

    def row_state(self, subtitle_id: int) -> RowState:
        state = self.rows.get(subtitle_id)
        if state is None:
            state = self.rows[subtitle_id] = RowState(self.floor)
        return state

    def summary(self) -> dict[str, Any]:
        document = self.document
        total = len(document.subtitles)
        translated = document.translated_count()
        return {
            "document_id": self.document_id,
            "title": self.title,
            "path": self.path,
            "revision": self.revision,
            "row_count": total,
            "translated_count": translated,
            "untranslated_count": total - translated,
            "diagnostic_count": len(document.diagnostics),
            "can_undo": bool(self.undo),
            "can_redo": bool(self.redo),
            "running": self.run_id is not None,
            "persistence": "workspace",
            "last_export": copy.deepcopy(self.last_export),
            "error": self.last_error,
            "source_state": self.source_state,
            "video_link": copy.deepcopy(self.video_link),
        }


class DocumentWorkspace:
    """Open subtitle documents, their rows and edit history."""

    def __init__(self, *, post_process: PostProcessSettings | None = None) -> None:
        self._documents: dict[str, WorkspaceDocument] = {}
        self._order: list[str] = []
        self.active_document_id: str | None = None
        self.post_process = post_process or PostProcessSettings()
        self._removed: deque = deque()

    # ---- lookup ---------------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._order)

    def get(self, document_id: Any) -> WorkspaceDocument:
        if not isinstance(document_id, str) or document_id not in self._documents:
            raise ProtocolError("document_not_found", "该字幕文档已关闭或不存在。", actions=("refresh",))
        return self._documents[document_id]

    def documents(self) -> list[WorkspaceDocument]:
        return [self._documents[key] for key in self._order]

    def find_by_path(self, path: str) -> WorkspaceDocument | None:
        key = path_key(path)
        return next((item for item in self._documents.values() if path_key(item.path) == key), None)

    # ---- import ---------------------------------------------------------------------------
    def import_files(self, payload: dict) -> dict:
        paths = payload.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_IMPORT_PATHS:
            raise ProtocolError("invalid_argument", f"请选择 1 到 {MAX_IMPORT_PATHS} 个 SRT 文件。")
        imported: list[dict] = []
        skipped: list[dict] = []
        for raw in paths:
            outcome = self._import_one(raw)
            if isinstance(outcome, WorkspaceDocument):
                imported.append(outcome.summary())
            else:
                skipped.append(outcome)
        if imported:
            self.active_document_id = imported[-1]["document_id"]
        return {"imported": imported, "skipped": skipped, "active_document_id": self.active_document_id,
                "documents": [item.summary() for item in self.documents()]}

    def _skip(self, path: Any, code: str, message: str) -> dict:
        shown = path if isinstance(path, str) and len(path) <= 260 else ""
        return {"path": shown, "code": code, "message": message}

    def _import_one(self, raw: Any) -> WorkspaceDocument | dict:
        if not isinstance(raw, str) or not raw or len(raw) > 1024 or "\x00" in raw:
            return self._skip(raw, "invalid_path", "文件路径无效。")
        path = Path(raw)
        if not path.is_absolute():
            return self._skip(raw, "invalid_path", "需要完整的文件路径。")
        if path.suffix.lower() != ".srt":
            return self._skip(raw, "unsupported_type", "仅支持 .srt 字幕文件。")
        try:
            stat = path.stat()
        except OSError:
            return self._skip(raw, "file_not_found", "找不到该文件或无法访问。")
        if not path.is_file():
            return self._skip(raw, "file_not_found", "该路径不是文件。")
        if stat.st_size > MAX_SRT_FILE_BYTES:
            return self._skip(raw, "file_too_large", "文件超过 32 MiB 的导入上限。")
        existing = self.find_by_path(raw)
        if existing is not None:
            self.active_document_id = existing.document_id
            return self._skip(raw, "already_open", "该文件已在列表中，已切换到它。")
        if len(self._documents) >= MAX_DOCUMENTS:
            return self._skip(raw, "workspace_full", f"已打开的文件达到 {MAX_DOCUMENTS} 个上限。")
        canonical = canonical_path(raw)
        try:
            document = SubtitleDocument.load(canonical, strict=False)
        except Exception as error:  # parse/encoding/IO failure of a user file
            logger.warning("SRT 导入失败: %s", type(error).__name__)
            return self._skip(raw, "parse_failed", "无法读取或解析该字幕文件。")
        if not document.subtitles:
            return self._skip(raw, "empty_document", "文件中未找到可用字幕。")
        if len(document.subtitles) > MAX_ROWS_PER_DOCUMENT:
            return self._skip(raw, "too_many_rows", f"字幕超过 {MAX_ROWS_PER_DOCUMENT:,} 行上限。")
        entry = self._add(document, Path(canonical).name)
        entry.source_sig = file_signature(canonical)
        return entry

    def _add(self, document: SubtitleDocument, title: str, document_id: str | None = None) -> WorkspaceDocument:
        entry = WorkspaceDocument(document_id or uuid.uuid4().hex, title, document)
        self._documents[entry.document_id] = entry
        self._order.append(entry.document_id)
        return entry

    def import_folder(self, payload: dict) -> dict:
        """Import every ``*.srt`` directly inside a folder (sorted, not recursive, like the Qt folder import)."""
        raw = payload.get("path")
        if not isinstance(raw, str) or not raw or len(raw) > 1024 or "\x00" in raw or not Path(raw).is_absolute():
            raise ProtocolError("invalid_path", "请选择文件夹的完整路径。")
        folder = Path(raw)
        try:
            files = sorted(item for item in folder.glob("*.srt") if item.is_file())
        except OSError:
            raise ProtocolError("folder_not_found", "找不到该文件夹或无法访问。") from None
        if not files:
            raise ProtocolError("no_srt_in_folder", "所选文件夹中没有 .srt 文件。")
        result = self.import_files({"paths": [str(item) for item in files[:MAX_IMPORT_PATHS]]})
        result.update({"folder": str(folder), "found": len(files), "truncated": len(files) > MAX_IMPORT_PATHS})
        return result

    def close_document(self, payload: dict) -> dict:
        """Remove a file from the list. By default a restorable record is kept (``discard`` drops it for good)."""
        entry = self.get(payload.get("document_id"))
        if entry.run_id is not None:
            raise ProtocolError("task_running", "该文件正在翻译，请先停止翻译再移除。")
        discard = payload.get("discard", False)
        if type(discard) is not bool:
            raise ProtocolError("invalid_argument", "discard 必须是开关值。")
        if not discard:
            self._keep_record(entry)
        del self._documents[entry.document_id]
        self._order.remove(entry.document_id)
        if self.active_document_id == entry.document_id:
            self.active_document_id = self._order[-1] if self._order else None
        return {"closed": entry.document_id, "active_document_id": self.active_document_id,
                "documents": [item.summary() for item in self.documents()], "records": self.record_views()}

    # ---- removed records (T07): "remove record only" keeps a restorable copy --------------------
    def _keep_record(self, entry: WorkspaceDocument) -> None:
        self._removed.append({
            "record_id": uuid.uuid4().hex, "document_id": entry.document_id, "title": entry.title,
            "path": entry.path, "row_count": len(entry.document.subtitles),
            "translated_count": entry.document.translated_count(),
            "state": entry.document.export_work_state(),
            "rows": {str(key): [value.revision, value.provenance] for key, value in entry.rows.items()},
            "revision": entry.revision, "floor": entry.floor, "source_sig": copy.deepcopy(entry.source_sig),
            "operation": copy.deepcopy(entry.operation), "video_link": copy.deepcopy(entry.video_link),
        })
        while len(self._removed) > MAX_REMOVED_RECORDS or sum(
                item["row_count"] for item in self._removed) > MAX_REMOVED_ROWS:
            self._removed.popleft()

    def record_views(self) -> list[dict[str, Any]]:
        return [{"record_id": item["record_id"], "title": item["title"], "path": item["path"],
                 "row_count": item["row_count"], "translated_count": item["translated_count"]}
                for item in reversed(self._removed)]

    def records(self, payload: dict | None = None) -> dict:
        return {"records": self.record_views()}

    def restore_record(self, payload: dict) -> dict:
        record_id = payload.get("record_id")
        record = next((item for item in self._removed if item["record_id"] == record_id), None)
        if record is None:
            raise ProtocolError("record_not_found", "该记录已不存在。", actions=("refresh",))
        if len(self._documents) >= MAX_DOCUMENTS:
            raise ProtocolError("workspace_full", f"已打开的文件达到 {MAX_DOCUMENTS} 个上限。")
        if self.find_by_path(record["path"]) is not None:
            raise ProtocolError("already_open", "该文件已在列表中，旧记录和译文仍保留。"
                                "请先仅移除列表中的当前记录，再恢复所选旧记录。")
        document = SubtitleDocument.from_work_state(record["state"])
        document_id = record["document_id"] if record["document_id"] not in self._documents else None
        entry = self._add(document, record["title"], document_id=document_id)
        entry.revision = int(record["revision"]) + 1
        entry.floor = entry.revision
        entry.source_sig = copy.deepcopy(record["source_sig"])
        entry.operation = copy.deepcopy(record.get("operation"))
        entry.video_link = copy.deepcopy(record.get("video_link"))
        self._check_source(entry)
        self._removed.remove(record)
        self.active_document_id = entry.document_id
        return {"restored": entry.summary(), "documents": [item.summary() for item in self.documents()],
                "active_document_id": self.active_document_id, "records": self.record_views()}

    def discard_records(self, payload: dict) -> dict:
        ids = payload.get("record_ids")
        if not isinstance(ids, list) or not ids:
            raise ProtocolError("invalid_argument", "请选择要删除的记录。")
        before = len(self._removed)
        self._removed = deque(item for item in self._removed if item["record_id"] not in set(map(str, ids)))
        return {"discarded": before - len(self._removed), "records": self.record_views()}

    def clear_finished(self, payload: dict | None = None) -> dict:
        """Remove (keeping restorable records) every idle file whose rows are all translated."""
        closed: list[str] = []
        for entry in list(self.documents()):
            total = len(entry.document.subtitles)
            if entry.run_id is None and total and entry.document.translated_count() == total:
                self.close_document({"document_id": entry.document_id})
                closed.append(entry.document_id)
        return {"closed": closed, "active_document_id": self.active_document_id,
                "documents": [item.summary() for item in self.documents()], "records": self.record_views()}

    def list_documents(self, payload: dict | None = None) -> dict:
        return {"documents": [item.summary() for item in self.documents()],
                "active_document_id": self.active_document_id}

    def set_active(self, payload: dict) -> dict:
        entry = self.get(payload.get("document_id"))
        self.active_document_id = entry.document_id
        return {"active_document_id": entry.document_id, "document": entry.summary()}

    # ---- rows -----------------------------------------------------------------------------
    @staticmethod
    def row_id(entry: WorkspaceDocument, subtitle_id: int) -> str:
        return f"{entry.document_id}:{subtitle_id}"

    def subtitle_id(self, entry: WorkspaceDocument, row_id: Any) -> int:
        prefix = f"{entry.document_id}:"
        if isinstance(row_id, str) and row_id.startswith(prefix):
            tail = row_id[len(prefix):]
            if tail.isdigit() and int(tail) in entry.document.id_to_row:
                return int(tail)
        raise ProtocolError("row_not_found", "目标字幕行已不存在。", actions=("refresh",))

    def row_view(self, entry: WorkspaceDocument, row_index: int) -> dict[str, Any]:
        document = entry.document
        subtitle = document.subtitles[row_index]
        state = entry.row_state(subtitle.id)
        translation = document.translations.get(subtitle.id, "")
        if document.is_real_translation(subtitle.id):
            status = "translated"
        elif subtitle.id in document.translations:
            status = "empty"
        else:
            status = "pending"
        return {
            "row_id": self.row_id(entry, subtitle.id),
            "number": row_index + 1,
            "subtitle_id": subtitle.id,
            "start": subtitle.start,
            "end": subtitle.end,
            "source": subtitle.text,
            "baseline_source": document.baseline_text(subtitle.id),
            "translation": translation,
            "status": status,
            "revision": state.revision,
            "provenance": state.provenance,
        }

    def rows(self, payload: dict) -> dict:
        entry = self.get(payload.get("document_id"))
        document = entry.document
        mode = payload.get("filter", "all")
        if mode not in {"all", "untranslated"}:
            raise ProtocolError("invalid_argument", "未知的行筛选方式。")
        indexes = (list(range(len(document.subtitles))) if mode == "all" else
                   [index for index, item in enumerate(document.subtitles) if not document.is_real_translation(item.id)])
        offset = integer(payload.get("offset", 0), "offset", maximum=len(indexes))
        limit = integer(payload.get("limit", 200), "limit", minimum=1, maximum=200)
        page: list[dict] = []
        used = 0
        for index in indexes[offset:offset + limit]:
            row = self.row_view(entry, index)
            size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if used + size > PAGE_BYTE_BUDGET:
                if not page:
                    raise ProtocolError("row_too_large", "单行字幕超过分页传输上限。")
                break
            page.append(row)
            used += size
        return {"document_id": entry.document_id, "revision": entry.revision, "offset": offset,
                "total": len(indexes), "document_total": len(document.subtitles), "filter": mode,
                "rows": page, "next_offset": offset + len(page),
                "has_more": offset + len(page) < len(indexes),
                "summary": entry.summary()}

    # ---- structure edits (T02/T03) --------------------------------------------------------
    def _structure_targets(self, payload: dict, minimum: int) -> tuple[WorkspaceDocument, list[int]]:
        entry = self.get(payload.get("document_id"))
        if entry.run_id is not None:
            raise ProtocolError("task_running", "该文件正在翻译，请先停止翻译再修改字幕行。")
        raw = payload.get("row_ids")
        if not isinstance(raw, list) or not minimum <= len(raw) <= MAX_STRUCTURE_ROWS:
            raise ProtocolError("invalid_argument", "请选择要处理的字幕行。" if minimum == 1 else "合并至少需要选择两行字幕。")
        subtitle_ids = list(dict.fromkeys(self.subtitle_id(entry, item) for item in raw))
        if len(subtitle_ids) < minimum:
            raise ProtocolError("invalid_argument", "合并至少需要选择两行字幕。")
        return entry, [entry.document.id_to_row[item] for item in subtitle_ids]

    def _after_structure_edit(self, entry: WorkspaceDocument) -> None:
        """Ids are renumbered 1..N: reset row state, history and make stale revisions conflict."""
        entry.revision += 1
        entry.floor = entry.revision
        entry.rows = {}
        entry.undo.clear()
        entry.redo.clear()
        entry.history_bytes = 0
        if entry.operation is not None:
            entry.operation = {**entry.operation, "status": "superseded"}

    def delete_rows(self, payload: dict, source_rules: Any = None) -> dict:
        entry, indexes = self._structure_targets(payload, 1)
        if len(set(indexes)) >= len(entry.document.subtitles):
            raise ProtocolError("invalid_argument", "不能删除全部字幕行；如需移除，请移除整个文件。")
        removed = entry.document.delete_rows(indexes, source_rules)
        self._after_structure_edit(entry)
        return {"document": entry.summary(), "removed": removed, "structure_changed": True}

    def merge_rows(self, payload: dict, source_rules: Any = None) -> dict:
        entry, indexes = self._structure_targets(payload, 2)
        merged = entry.document.merge_rows(indexes, self.post_process, source_rules)
        if merged is None:
            raise ProtocolError("invalid_argument", "合并至少需要选择两行字幕。")
        self._after_structure_edit(entry)
        span = max(indexes) - min(indexes) + 1
        return {"document": entry.summary(), "merged_row_id": self.row_id(entry, entry.document.subtitles[merged].id),
                "merged_count": span, "structure_changed": True}

    # ---- source identity (T14) ------------------------------------------------------------
    def _check_source(self, entry: WorkspaceDocument) -> str | None:
        """Compare the source SRT with the identity saved with the work state; returns a note when it differs."""
        path = entry.path
        if not path or not Path(path).is_file():
            entry.source_state = "missing"
            entry.last_error = "原 SRT 文件已找不到；译文仍可编辑和导出。"
            return entry.last_error
        current = file_signature(path)
        saved = entry.source_sig
        if saved is None:
            entry.source_sig = current
            entry.source_state = "ok"
            return None
        if current is not None and (current["size"], current["mtime_ns"]) == (saved["size"], saved["mtime_ns"]):
            entry.source_state = "ok"
            return None
        if current is not None and saved.get("sha256") and current["sha256"] == saved["sha256"]:
            entry.source_sig = current  # only touched
            entry.source_state = "ok"
            return None
        entry.source_state = "changed"
        entry.last_error = "原 SRT 文件在上次保存后已变化：请选择继续使用已保存的工作文档，或重新读取文件。"
        return f"{entry.title}：原 SRT 文件已变化。"

    def resolve_source(self, payload: dict) -> dict:
        """Settle a changed/missing source: keep the saved work document, or reload the file (keeping matching rows)."""
        entry = self.get(payload.get("document_id"))
        if entry.run_id is not None:
            raise ProtocolError("task_running", "该文件正在翻译，请先停止翻译再处理源文件变化。")
        choice = payload.get("choice")
        if choice not in {"keep_saved", "reload"}:
            raise ProtocolError("invalid_argument", "请选择继续使用已保存的工作文档或重新读取文件。")
        if choice == "keep_saved":
            entry.source_sig = file_signature(entry.path)
            entry.source_state = "ok"
            entry.last_error = ""
            return {"document": entry.summary(), "choice": choice}
        if not entry.path or not Path(entry.path).is_file():
            raise ProtocolError("file_not_found", "原 SRT 文件已找不到，无法重新读取。")
        if Path(entry.path).stat().st_size > MAX_SRT_FILE_BYTES:
            raise ProtocolError("file_too_large", "文件超过 32 MiB 的导入上限。")
        try:
            fresh = SubtitleDocument.load(entry.path, strict=False)
        except Exception:
            raise ProtocolError("parse_failed", "无法读取或解析该字幕文件。") from None
        if not fresh.subtitles or len(fresh.subtitles) > MAX_ROWS_PER_DOCUMENT:
            raise ProtocolError("parse_failed", "文件中没有可用字幕或行数超过上限。")
        old = entry.document
        carried = 0
        old_rows = {(sub.start, sub.end, old.baseline_text(sub.id)): sub.id for sub in old.subtitles}
        for sub in fresh.subtitles:
            old_id = old_rows.get((sub.start, sub.end, fresh.baseline_text(sub.id)))
            if old_id is not None and old_id in old.translations:
                fresh.translations[sub.id] = old.translations[old_id]
                if old_id in old.raw_translations:
                    fresh.raw_translations[sub.id] = old.raw_translations[old_id]
                carried += 1
        fresh.translation_fingerprint = old.translation_fingerprint if carried else ""
        entry.document = fresh
        entry.source_sig = file_signature(entry.path)
        entry.source_state = "ok"
        entry.last_error = ""
        self._after_structure_edit(entry)
        return {"document": entry.summary(), "choice": choice, "carried_translations": carried,
                "row_count": len(fresh.subtitles)}

    # ---- edits ----------------------------------------------------------------------------
    def edit(self, payload: dict) -> dict:
        entry = self.get(payload.get("document_id"))
        subtitle_id = self.subtitle_id(entry, payload.get("row_id"))
        state = entry.row_state(subtitle_id)
        expected = integer(payload.get("expected_revision"), "expected_revision")
        if expected != state.revision:
            raise ProtocolError("revision_conflict", "该行已变化（可能刚收到翻译结果）；请刷新后保留输入重新提交。", actions=("refresh",))
        if payload.get("field", "translation") != "translation":
            raise ProtocolError("invalid_argument", "目前只能编辑译文。")
        value = text(payload.get("value"), "translation")
        document = entry.document
        before_t = document.translations.get(subtitle_id)
        before_r = document.raw_translations.get(subtitle_id)
        document.update_translation(subtitle_id, value, self.post_process)
        after_t = document.translations[subtitle_id]
        after_r = document.raw_translations[subtitle_id]
        size = sum(len((part or "").encode("utf-8")) for part in (before_t, before_r, after_t, after_r)) + 64
        self._record(entry, EditEntry(subtitle_id, before_t, before_r, state.provenance, after_t, after_r, size))
        state.revision += 1
        state.provenance = "manual"
        entry.revision += 1
        return {"document": entry.summary(), "row": self.row_view(entry, document.id_to_row[subtitle_id]),
                "persistence": "workspace"}

    @staticmethod
    def _record(entry: WorkspaceDocument, item: EditEntry) -> None:
        entry.history_bytes -= sum(old.size for old in entry.redo)
        entry.redo.clear()
        entry.undo.append(item)
        entry.history_bytes += item.size
        while len(entry.undo) > MAX_HISTORY or entry.history_bytes > MAX_HISTORY_BYTES:
            entry.history_bytes -= entry.undo.popleft().size

    def _apply_history(self, entry: WorkspaceDocument, item: EditEntry, *, backwards: bool) -> dict:
        document = entry.document
        current_t = document.translations.get(item.subtitle_id)
        current_r = document.raw_translations.get(item.subtitle_id)
        expect_t, expect_r = ((item.after_translation, item.after_raw) if backwards
                              else (item.before_translation, item.before_raw))
        if (current_t, current_r) != (expect_t, expect_r):
            raise ProtocolError("history_conflict", "该行译文已被后续的翻译或编辑改变，无法撤销/重做这一步。")
        state = entry.row_state(item.subtitle_id)
        target_t, target_r = ((item.before_translation, item.before_raw) if backwards
                              else (item.after_translation, item.after_raw))
        for store, value in ((document.translations, target_t), (document.raw_translations, target_r)):
            if value is None:
                store.pop(item.subtitle_id, None)
            else:
                store[item.subtitle_id] = value
        state.revision += 1
        state.provenance = item.before_provenance if backwards else "manual"
        entry.revision += 1
        return {"document": entry.summary(), "row": self.row_view(entry, document.id_to_row[item.subtitle_id]),
                "persistence": "workspace"}

    def undo(self, payload: dict) -> dict:
        entry = self.get(payload.get("document_id"))
        if not entry.undo:
            raise ProtocolError("nothing_to_undo", "没有可撤销的译文编辑。")
        item = entry.undo.pop()
        entry.history_bytes -= item.size
        result = self._apply_history(entry, item, backwards=True)
        entry.redo.append(item)
        entry.history_bytes += item.size
        result["document"] = entry.summary()
        return result

    def redo(self, payload: dict) -> dict:
        entry = self.get(payload.get("document_id"))
        if not entry.redo:
            raise ProtocolError("nothing_to_redo", "没有可重做的译文编辑。")
        item = entry.redo.pop()
        entry.history_bytes -= item.size
        result = self._apply_history(entry, item, backwards=False)
        entry.undo.append(item)
        entry.history_bytes += item.size
        result["document"] = entry.summary()
        return result

    # ---- machine results ------------------------------------------------------------------
    def apply_machine_translations(
        self, entry: WorkspaceDocument, translations: dict[int, str], post: PostProcessSettings,
        *, skip: set[int], replace_existing: bool = True,
    ) -> list[int]:
        """Store model output for rows that were not touched by the user meanwhile."""
        changed: list[int] = []
        document = entry.document
        for subtitle_id, raw_text in translations.items():
            if subtitle_id in skip or subtitle_id not in document.id_to_row:
                continue
            if not replace_existing and document.is_real_translation(subtitle_id):
                continue
            document.set_translation(subtitle_id, raw_text, post)
            state = entry.row_state(subtitle_id)
            state.revision += 1
            state.provenance = "machine"
            changed.append(subtitle_id)
        if changed:
            entry.revision += 1
        return changed

    def fill_missing(self, entry: WorkspaceDocument, skip: set[int]) -> list[int]:
        before = {sub_id for sub_id in entry.document.translations}
        changed = [sub_id for sub_id in entry.document.fill_missing_as_empty() if sub_id not in skip]
        for sub_id in changed:
            entry.row_state(sub_id).revision += 1
        if changed or before != set(entry.document.translations):
            entry.revision += 1
        return changed

    def clear_translations(self, entry: WorkspaceDocument) -> list[int]:
        changed = entry.document.clear_translations()
        for sub_id in changed:
            state = entry.row_state(sub_id)
            state.revision += 1
            state.provenance = "source"
        if changed:
            entry.revision += 1
            entry.undo.clear()
            entry.redo.clear()
            entry.history_bytes = 0
        return changed

    # ---- persistence ----------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        return {
            "version": SNAPSHOT_VERSION,
            "active_document_id": self.active_document_id,
            "documents": [
                {"document_id": item.document_id, "title": item.title, "revision": item.revision,
                 "floor": item.floor, "source_sig": item.source_sig, "video_link": item.video_link,
                 "operation": item.operation,
                 "state": item.document.export_work_state(),
                 "rows": {str(key): [value.revision, value.provenance] for key, value in item.rows.items()}}
                for item in self.documents()
            ],
            "removed": list(self._removed),
        }

    def restore(self, data: Any) -> list[str]:
        """Load a snapshot; returns human-readable notes for entries that were dropped."""
        notes: list[str] = []
        if not isinstance(data, dict) or data.get("version") != SNAPSHOT_VERSION:
            return ["工作区快照版本不受支持，已忽略。"]
        for item in data.get("documents", [])[:MAX_DOCUMENTS]:
            try:
                state = item["state"]
                document = SubtitleDocument.from_work_state(state)
                entry = self._add(document, str(item.get("title") or Path(document.path).name),
                                  document_id=str(item["document_id"]))
                entry.revision = int(item.get("revision", 0))
                entry.floor = int(item.get("floor", 0))
                sig = item.get("source_sig")
                entry.source_sig = sig if isinstance(sig, dict) else None
                link = item.get("video_link")
                entry.video_link = link if isinstance(link, dict) else None
                operation = item.get("operation")
                if isinstance(operation, dict) and isinstance(operation.get("operation_id"), str):
                    entry.operation = dict(operation)
                    if entry.operation.get("status") in {"waiting", "running"}:
                        entry.operation["status"] = "interrupted"
                for key, value in (item.get("rows") or {}).items():
                    sub_id = int(key)
                    if sub_id in document.id_to_row:
                        entry.rows[sub_id] = RowState(int(value[0]), str(value[1]))
                note = self._check_source(entry)
                if note:
                    notes.append(note)
            except Exception as error:
                logger.warning("工作区文档恢复失败: %s", type(error).__name__)
                notes.append("有一个文档无法从快照恢复，已跳过。")
        for record in (data.get("removed") or [])[:MAX_REMOVED_RECORDS]:
            if isinstance(record, dict) and {"record_id", "state", "title", "path", "document_id"} <= set(record):
                self._removed.append(record)
        active = data.get("active_document_id")
        self.active_document_id = active if active in self._documents else (self._order[-1] if self._order else None)
        return notes


class WorkspaceStore:
    """Atomic JSON file for the private WinUI workspace snapshot."""

    def __init__(self, path: str | Path | None = None) -> None:
        from subforge_app.local_data_paths import WINUI_WORKSPACE_PATH

        self.path = Path(path) if path is not None else WINUI_WORKSPACE_PATH

    def load(self) -> Any | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            raise
        try:
            return json.loads(raw)
        except ValueError:
            damaged = self.path.with_name(self.path.name + ".corrupt")
            try:
                os.replace(self.path, damaged)
            except OSError:
                pass
            return None

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)


__all__ = [
    "DocumentWorkspace", "WorkspaceDocument", "WorkspaceStore", "canonical_path", "path_key",
    "EMPTY_PLACEHOLDER", "MAX_TEXT_BYTES",
]
