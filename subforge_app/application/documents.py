"""Bounded, synthetic subtitle workspace with revisioned edit transactions.

This is a protocol exercise, not a second implementation of the product's
translation controller or persistent subtitle format.
"""

from __future__ import annotations

import copy
import json
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import uuid4

from subforge_app.frontend_bridge.protocol import ProtocolError


MAX_TEXT_BYTES = 64 * 1024
PAGE_BYTE_BUDGET = 768 * 1024
MAX_TRANSACTION_ROWS = 200
MAX_HISTORY = 200
MAX_HISTORY_BYTES = 8 * 1024 * 1024
MAX_TIME_MS = 3_599_999_999


def integer(value: Any, name: str, *, minimum: int = 0, maximum: int = 2**53 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProtocolError("invalid_argument", f"{name} 必须是范围内的整数。")
    return value


def text(value: Any, name: str) -> str:
    try:
        valid = isinstance(value, str) and len(value.encode("utf-8")) <= MAX_TEXT_BYTES and "\x00" not in value
    except UnicodeEncodeError:
        valid = False
    if not valid:
        raise ProtocolError("invalid_argument", f"{name} 文本无效或超过长度限制。")
    return value.replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class SyntheticRow:
    row_id: str
    start_ms: int
    end_ms: int
    source: str
    translation: str = ""
    revision: int = 0
    baseline_source: str = ""
    raw_translation: str = ""
    provenance: str = "synthetic"
    cue_id: str = ""


@dataclass
class EditTransaction:
    before_order: tuple[str, ...] | None
    after_order: tuple[str, ...] | None
    before: dict[str, SyntheticRow]
    after: dict[str, SyntheticRow]
    bytes_used: int


@dataclass
class SyntheticDocument:
    document_id: str
    title: str
    rows: dict[str, SyntheticRow]
    order: list[str]
    revision: int = 0
    run_id: str | None = None
    undo: deque[EditTransaction] = field(default_factory=deque)
    redo: deque[EditTransaction] = field(default_factory=deque)
    history_bytes: int = 0
    positions: dict[str, int] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.reindex()

    def reindex(self) -> None:
        self.positions = {row_id: number for number, row_id in enumerate(self.order, 1)}

    def summary(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "title": self.title,
            "revision": self.revision,
            "row_count": len(self.order),
            "persistence": "memory_only",
            "can_undo": bool(self.undo),
            "can_redo": bool(self.redo),
        }


class SyntheticDocumentService:
    """Own one synthetic workspace; reloading invalidates all previous IDs."""

    def __init__(self) -> None:
        self._document: SyntheticDocument | None = None

    def synthetic(self, payload: dict) -> dict:
        count = integer(payload.get("count", 1000), "count", minimum=1, maximum=50_000)
        if count not in {1000, 10_000, 50_000}:
            raise ProtocolError("invalid_argument", "请选择 1,000、10,000 或 50,000 行合成数据。")
        document_id = uuid4().hex
        rows = {}
        for index in range(count):
            row_id = f"{document_id}:{index + 1}"
            source = f"Synthetic subtitle {index + 1}. 合成字幕第 {index + 1} 行。"
            if index % 17 == 0:
                source += "\nA second line. 第二行文本。"
            rows[row_id] = SyntheticRow(
                row_id=row_id,
                start_ms=index * 2500,
                end_ms=index * 2500 + 2000,
                source=source,
                baseline_source=source,
            )
        self._document = SyntheticDocument(document_id, f"合成字幕 {count:,} 行", rows, list(rows))
        return self._document.summary()

    def _get(self, payload: dict) -> SyntheticDocument:
        document = self._document
        if document is None or payload.get("document_id") != document.document_id:
            raise ProtocolError("document_not_found", "该字幕文档已关闭或已被替换。", actions=("refresh",))
        return document

    @staticmethod
    def _expected(document: SyntheticDocument, payload: dict) -> None:
        expected = integer(payload.get("expected_revision"), "expected_revision")
        if expected != document.revision:
            raise ProtocolError("revision_conflict", "字幕已变化；请刷新后保留并重新提交输入。", actions=("refresh",))

    @staticmethod
    def _row(document: SyntheticDocument, row_id: Any) -> SyntheticRow:
        if not isinstance(row_id, str) or row_id not in document.rows:
            raise ProtocolError("row_not_found", "目标字幕行已不存在。", actions=("refresh",))
        return document.rows[row_id]

    @staticmethod
    def _view(row: SyntheticRow, number: int) -> dict:
        return {"number": number, **asdict(row)}

    def list_documents(self, payload: dict) -> dict:
        return {"documents": [self._document.summary()] if self._document else []}

    def import_text(self, payload: dict) -> dict:
        """Exercise existing strict parsing with supplied synthetic SRT text.

        No path is accepted, no encoding detection reads a file, and the
        workspace remains explicitly memory-only.
        """
        from subforge_app.speech.output import parse_srt

        content = payload.get("content")
        if not isinstance(content, str) or not content or len(content.encode("utf-8")) > 192 * 1024 or "\x00" in content:
            raise ProtocolError("invalid_argument", "合成 SRT 文本为空或超过导入上限。")
        title = payload.get("title", "合成 SRT 文本")
        if not isinstance(title, str) or not title or len(title) > 128 or "\x00" in title:
            raise ProtocolError("invalid_argument", "合成文档名称无效。")
        try:
            cues = parse_srt(content)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ProtocolError("invalid_srt", "合成 SRT 文本存在结构或时间问题。") from exc
        if not 1 <= len(cues) <= 50_000 or len({cue.cue_id for cue in cues}) != len(cues):
            raise ProtocolError("invalid_srt", "合成 SRT 行数无效或字幕序号重复。")
        document_id = uuid4().hex
        rows = {}
        for index, cue in enumerate(cues):
            row_id = f"{document_id}:{index + 1}"
            source = text(cue.text, "source")
            rows[row_id] = SyntheticRow(
                row_id=row_id,
                start_ms=integer(round(cue.start * 1000), "start_ms", maximum=MAX_TIME_MS),
                end_ms=integer(round(cue.end * 1000), "end_ms", maximum=MAX_TIME_MS),
                source=source,
                baseline_source=source,
                cue_id=cue.cue_id,
            )
        self._document = SyntheticDocument(document_id, title, rows, list(rows))
        return self._document.summary()

    def export_text(self, payload: dict) -> dict:
        """Return a bounded SRT page, with no file creation or saved claim."""
        from subforge_app.srt_parser import Subtitle, generate_bilingual, generate_original_srt, generate_translated_srt

        document = self._get(payload)
        mode = payload.get("mode", "original")
        if not isinstance(mode, str) or mode not in {"original", "translated", "bilingual"}:
            raise ProtocolError("invalid_argument", "未知字幕文本导出模式。")
        page = self.rows(payload)
        subtitles = []
        translations = {}
        for row in page["rows"]:
            cue_id = row["cue_id"] or str(row["number"])
            subtitles.append(Subtitle(id=cue_id, start=self._timestamp(row["start_ms"]), end=self._timestamp(row["end_ms"]), text=row["source"]))
            if row["translation"]:
                translations[cue_id] = row["translation"]
        content = (generate_original_srt(subtitles) if mode == "original" else generate_translated_srt(subtitles, translations) if mode == "translated" else generate_bilingual(subtitles, translations))
        return {"document_id": document.document_id, "revision": document.revision, "offset": page["offset"], "count": len(page["rows"]), "total": page["total"], "has_more": page["has_more"], "content": content, "encoding": "utf-8", "persistence": "memory_only"}

    @staticmethod
    def _timestamp(milliseconds: int) -> str:
        hours, rest = divmod(milliseconds, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, millis = divmod(rest, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"

    def rows(self, payload: dict) -> dict:
        document = self._get(payload)
        offset = integer(payload.get("offset", 0), "offset", maximum=len(document.order))
        limit = integer(payload.get("limit", 200), "limit", minimum=1, maximum=200)
        page = []
        byte_count = 0
        for number, row_id in enumerate(document.order[offset:offset + limit], offset + 1):
            row = self._view(document.rows[row_id], number)
            size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if size + byte_count > PAGE_BYTE_BUDGET:
                if not page:
                    raise ProtocolError("row_too_large", "单行字幕超过分页传输上限。")
                break
            page.append(row)
            byte_count += size
        return {
            "document_id": document.document_id,
            "revision": document.revision,
            "offset": offset,
            "total": len(document.order),
            "rows": page,
            "has_more": offset + len(page) < len(document.order),
        }

    @staticmethod
    def _change(row: SyntheticRow, change: dict) -> None:
        field_name = change.get("field")
        if not isinstance(field_name, str):
            raise ProtocolError("invalid_argument", "字幕字段名称必须是文字。")
        if field_name in {"source", "translation"}:
            value = text(change.get("value"), str(field_name))
            setattr(row, field_name, value)
            if field_name == "source":
                # A deliberate source edit establishes a new current baseline;
                # this API never accepts a rule-generated display projection.
                row.baseline_source = value
            else:
                # Match SubtitleDocument.update_translation: an explicit manual
                # edit replaces the raw input for later post-processing too.
                row.raw_translation = value
            row.provenance = "manual"
        elif field_name in {"start_ms", "end_ms"}:
            setattr(row, field_name, integer(change.get("value"), str(field_name), maximum=MAX_TIME_MS))
        else:
            raise ProtocolError("invalid_argument", "该字幕字段不可编辑。")
        if row.end_ms <= row.start_ms:
            raise ProtocolError("invalid_time_range", "结束时间必须晚于开始时间。")

    @staticmethod
    def _record(document: SyntheticDocument, transaction: EditTransaction) -> None:
        document.history_bytes -= sum(entry.bytes_used for entry in document.redo)
        document.redo.clear()
        document.undo.append(transaction)
        document.history_bytes += transaction.bytes_used
        while len(document.undo) > MAX_HISTORY or document.history_bytes > MAX_HISTORY_BYTES:
            document.history_bytes -= document.undo.popleft().bytes_used

    def edit(self, payload: dict) -> dict:
        result = self.batch({**payload, "action": "edit", "changes": [payload]})
        document = self._get(payload)
        row = self._row(document, payload.get("row_id"))
        return {**result, "row": self._view(row, document.positions[row.row_id])}

    def batch(self, payload: dict) -> dict:
        document = self._get(payload)
        self._expected(document, payload)
        action = payload.get("action")
        if not isinstance(action, str):
            raise ProtocolError("invalid_argument", "字幕事务名称必须是文字。")
        before_order = after_order = None
        if action == "edit":
            changes = payload.get("changes")
            if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_TRANSACTION_ROWS:
                raise ProtocolError("invalid_argument", "批量编辑需要 1 到 200 项变更。")
            before: dict[str, SyntheticRow] = {}
            after: dict[str, SyntheticRow] = {}
            for change in changes:
                if not isinstance(change, dict):
                    raise ProtocolError("invalid_argument", "批量编辑项必须是对象。")
                row = self._row(document, change.get("row_id"))
                before.setdefault(row.row_id, copy.copy(row))
                candidate = after.setdefault(row.row_id, copy.copy(row))
                self._change(candidate, change)
        elif action in {"delete", "merge"}:
            row_ids = payload.get("row_ids")
            if not isinstance(row_ids, list) or not 1 <= len(row_ids) <= MAX_TRANSACTION_ROWS:
                raise ProtocolError("invalid_argument", "结构编辑需要选择 1 到 200 行。")
            if any(not isinstance(row_id, str) for row_id in row_ids) or len(set(row_ids)) != len(row_ids):
                raise ProtocolError("invalid_argument", "字幕行身份必须有效且不能重复。")
            before = {row_id: copy.copy(self._row(document, row_id)) for row_id in row_ids}
            selected = set(row_ids)
            ordered = [row_id for row_id in document.order if row_id in selected]
            before_order = tuple(document.order)
            after_order = tuple(row_id for row_id in document.order if row_id not in selected)
            after = {}
            if action == "merge":
                indices = [document.positions[row_id] - 1 for row_id in ordered]
                if len(indices) < 2 or indices[-1] - indices[0] + 1 != len(indices):
                    raise ProtocolError("invalid_argument", "合并需要至少两行连续字幕。")
                merged = copy.copy(before[ordered[0]])
                merged.end_ms = before[ordered[-1]].end_ms
                merged.source = text("\n".join(before[row_id].source for row_id in ordered), "source")
                merged.baseline_source = text("\n".join(before[row_id].baseline_source for row_id in ordered), "source")
                merged.translation = text("\n".join(before[row_id].translation for row_id in ordered), "translation")
                merged.raw_translation = text("\n".join(before[row_id].raw_translation for row_id in ordered), "translation")
                merged.provenance = "manual"
                after[merged.row_id] = merged
                after_order = tuple(row_id for row_id in document.order if row_id not in selected or row_id == merged.row_id)
        else:
            raise ProtocolError("invalid_argument", "未知字幕事务。")
        size = sum(len(json.dumps(asdict(row), ensure_ascii=False).encode("utf-8")) for row in [*before.values(), *after.values()])
        if before_order is not None:
            size += sum(len(row_id) for row_id in before_order) * 2
        transaction = EditTransaction(before_order, after_order, before, after, size)
        self._apply(document, transaction, backwards=False)
        self._record(document, transaction)
        return {"document": document.summary(), "persistence": "memory_only"}

    @staticmethod
    def _apply(document: SyntheticDocument, transaction: EditTransaction, *, backwards: bool) -> None:
        desired = transaction.before if backwards else transaction.after
        for row_id in transaction.before.keys() | transaction.after.keys():
            if row_id in desired:
                restored = copy.copy(desired[row_id])
                current = document.rows.get(row_id)
                restored.revision = max(restored.revision, current.revision if current else -1, document.revision) + 1
                document.rows[row_id] = restored
            else:
                document.rows.pop(row_id, None)
        order = transaction.before_order if backwards else transaction.after_order
        if order is not None:
            document.order = list(order)
            document.reindex()
        document.revision += 1
        # All runs predating an edit, undo, redo or structural change are stale.
        document.run_id = None

    def undo(self, payload: dict) -> dict:
        document = self._get(payload)
        self._expected(document, payload)
        if not document.undo:
            raise ProtocolError("nothing_to_undo", "没有可撤销的字幕编辑。")
        transaction = document.undo.pop()
        self._apply(document, transaction, backwards=True)
        document.redo.append(transaction)
        return {"document": document.summary(), "persistence": "memory_only"}

    def redo(self, payload: dict) -> dict:
        document = self._get(payload)
        self._expected(document, payload)
        if not document.redo:
            raise ProtocolError("nothing_to_redo", "没有可重做的字幕编辑。")
        transaction = document.redo.pop()
        self._apply(document, transaction, backwards=False)
        document.undo.append(transaction)
        return {"document": document.summary(), "persistence": "memory_only"}

    def begin_run(self, payload: dict) -> dict:
        document = self._get(payload)
        self._expected(document, payload)
        document.run_id = uuid4().hex
        return {"document_id": document.document_id, "run_id": document.run_id, "revision": document.revision}

    def apply_machine_result(self, payload: dict) -> dict:
        document = self._get(payload)
        self._expected(document, payload)
        if document.run_id is None or payload.get("run_id") != document.run_id:
            raise ProtocolError("stale_run", "该自动结果来自已失效的运行批次。")
        row = self._row(document, payload.get("row_id"))
        if integer(payload.get("expected_row_revision"), "expected_row_revision") != row.revision:
            raise ProtocolError("revision_conflict", "该字幕已人工修改，旧自动结果已拒绝。")
        row.translation = text(payload.get("translation"), "translation")
        row.raw_translation = row.translation
        row.provenance = "synthetic_machine"
        row.revision += 1
        document.revision += 1
        return {"document": document.summary(), "row": self._view(row, document.positions[row.row_id]), "persistence": "memory_only"}
