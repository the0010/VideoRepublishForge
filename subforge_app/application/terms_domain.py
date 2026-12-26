"""Terms (glossary / proper-noun tables and presets) domain of the WinUI host.

The tables, the ``subforge.terms`` document format, presets and the common-word risk rules are the
product's own (``core.terms``): this domain only edits the live managers of the *current preset* row by
row and saves each change through exactly the code the Qt dialogs use.

* Saving glossary rules that contain common words needs a one-use decision (``needs_decision``,
  kind ``common_words``); the answer is valid for this one save only and is bound to a digest of the rules.
* A table that failed to load completely is read-only (writing it back would delete the records that could
  not be parsed); only an explicit import that replaces it restores write access.
* Switching/creating presets while a translation runs is refused: a run uses one preset from start to end.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.terms.matching import Rule, conflicting_source_groups, rule_key
from subforge_app.frontend_bridge.protocol import ProtocolError

from .routing import DomainRegistration

logger = logging.getLogger(__name__)

TABLES = ("glossary", "proper_nouns")
PAGE_LIMIT = 500
MAX_ROWS = 100_000
TEXT_LIMIT = 500
OPERATION_LABELS = {"save": "保存", "export": "导出", "copy": "复制预设"}
STAGE_CHUNK = 1000
RISK_ROWS_LIMIT = 500


def risk_effect_text(risk: Any) -> str:
    """The same wording as the Qt warning dialog (``gui.common_word_warning.effect_text``), without Qt."""
    prefix = "规则未启用。 " if not risk.enabled else ""
    if risk.effect_kind == "identical":
        return prefix + "源和目标相同，替换文本不变；仍会作为专名候选。"
    if risk.effect_kind == "case_only":
        return prefix + "只改变大小写，仍可能被模型当作专名。"
    return prefix + "普通句中的词可能被替换，或被模型误认为专名。"


class TermsDomain:
    def __init__(
        self,
        *,
        settings: Any,
        decisions: Any,
        translation_busy: Callable[[], bool],
        catalog: Any = None,
        risk_check: Callable[[Any], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._decisions = decisions
        self._translation_busy = translation_busy
        self._catalog = catalog
        self._risk_check = risk_check
        self._tables: Any = None
        self._tables_id = ""
        self._load_error = ""
        #: Whole-table drafts (E01): rows staged in chunks, then replaced in one saved transaction.
        self._staging: dict[str, dict[str, Any]] = {}
        #: Rows read from an import file, offered to the draft page by page (never saved by themselves).
        self._imports: dict[str, dict[str, Any]] = {}

    # ---- helpers ----------------------------------------------------------------------------
    def _catalog_obj(self) -> Any:
        if self._catalog is None:
            from core.terms.presets import TermPresetCatalog

            self._catalog = TermPresetCatalog()
        return self._catalog

    def _check(self, rules: list[Rule]) -> Any:
        if self._risk_check is not None:
            return self._risk_check(rules)
        from core.terms.common_word_risk import check_rules

        return check_rules(rules)

    def _current_id(self) -> str:
        from core.terms.presets import DEFAULT_PRESET_ID

        return str(self._settings.values().get("current_term_preset_id") or DEFAULT_PRESET_ID)

    def _open(self) -> Any:
        """The tables of the current preset (reloaded when the stored preset id changed)."""
        from core.terms.presets import DEFAULT_PRESET_ID

        preset_id = self._current_id()
        if self._tables is not None and self._tables_id == preset_id:
            return self._tables
        catalog = self._catalog_obj()
        for candidate in dict.fromkeys([preset_id, DEFAULT_PRESET_ID]):
            try:
                self._tables = catalog.open(candidate)
                self._tables_id = candidate
                self._load_error = "" if candidate == preset_id else "当前预设无法加载，已显示默认预设。"
                return self._tables
            except Exception as error:
                logger.warning("术语预设无法加载 | id=%s | %s", candidate, type(error).__name__)
                self._load_error = "术语预设无法加载。"
        raise ProtocolError("terms_unavailable", "术语表无法加载，请检查 terms.json 是否损坏。")

    def _manager(self, payload: dict) -> Any:
        table = payload.get("table")
        if table not in TABLES:
            raise ProtocolError("invalid_argument", "请选择字段替换表或专有名词表。")
        tables = self._open()
        return tables.glossary if table == "glossary" else tables.proper_nouns

    def _items(self, table: str, manager: Any) -> list[Any]:
        return list(manager.rules if table == "glossary" else manager.entries)

    def _require_idle(self) -> None:
        if self._translation_busy():
            raise ProtocolError("task_running", "翻译正在进行：运行期间不能切换或修改术语预设，请先停止翻译。")

    @staticmethod
    def _require_writable(manager: Any) -> None:
        if manager.load_failed:
            raise ProtocolError("terms_read_only",
                                "词表加载不完整，已进入只读模式以免覆盖无法解析的记录；请先导入一份完整文件来替换它。")

    @staticmethod
    def _row(index: int, item: Any) -> dict[str, Any]:
        return {"index": index, "source": item.source, "target": item.target, "enable": bool(item.enable)}

    # ---- registration -----------------------------------------------------------------------
    def registration(self) -> DomainRegistration:
        methods = {
            "terms.state": self.state,
            "terms.list": self.list_rows,
            "terms.upsert": self.upsert,
            "terms.delete": self.delete,
            "terms.set_enabled": self.set_enabled,
            "terms.move": self.move,
            "terms.import_file": self.import_file,
            "terms.export_file": self.export_file,
            "terms.stage_rows": self.stage_rows,
            "terms.replace_table": self.replace_table,
            "terms.import_preview": self.import_preview,
            "terms.import_rows": self.import_rows,
            "terms.preset_activate": self.preset_activate,
            "terms.preset_create": self.preset_create,
            "terms.preset_copy": self.preset_copy,
            "terms.preset_rename": self.preset_rename,
            "terms.preset_delete": self.preset_delete,
        }
        return DomainRegistration(
            name="terms", prefixes=("terms.",), methods=methods,
            side_effect_methods=frozenset(set(methods) - {"terms.state", "terms.list", "terms.import_rows"}),
        )

    # ---- reads ------------------------------------------------------------------------------
    def state(self, payload: dict | None = None) -> dict[str, Any]:
        from core.terms.presets import DEFAULT_PRESET_ID

        tables = self._open()
        presets = [{"id": p.id, "name": p.name} for p in self._catalog_obj().list()]
        return {
            "presets": presets, "current_id": self._tables_id, "is_default": self._tables_id == DEFAULT_PRESET_ID,
            "counts": {"glossary": len(tables.glossary.rules), "proper_nouns": len(tables.proper_nouns.entries)},
            "read_only": {"glossary": bool(tables.glossary.load_failed), "proper_nouns": bool(tables.proper_nouns.load_failed)},
            "translation_busy": bool(self._translation_busy()), "notice": self._load_error,
            "format": "subforge.terms",
        }

    def list_rows(self, payload: dict) -> dict[str, Any]:
        manager = self._manager(payload)
        table = payload["table"]
        offset = payload.get("offset", 0)
        limit = payload.get("limit", 200)
        query = payload.get("query", "")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= PAGE_LIMIT \
                or not isinstance(query, str) or len(query) > TEXT_LIMIT:
            raise ProtocolError("invalid_argument", "分页或搜索参数无效。")
        items = self._items(table, manager)
        conflicts = conflicting_source_groups([item.source for item in items])
        conflicted = {index for rows in conflicts.values() for index in rows}
        needle = query.strip().casefold()
        matched = [i for i, item in enumerate(items)
                   if not needle or needle in item.source.casefold() or needle in item.target.casefold()]
        page = matched[offset:offset + limit]
        return {
            "table": table, "total": len(items), "matched": len(matched), "offset": offset,
            "rows": [{**self._row(i, items[i]), "conflict": i in conflicted} for i in page],
            "conflict_count": len(conflicted), "read_only": bool(manager.load_failed),
            "digest": self._table_digest(items),
        }

    @staticmethod
    def _table_digest(items: list[Any]) -> str:
        """Identity of the saved rows; a whole-table draft is refused when the table changed meanwhile."""
        text = json.dumps([[item.source, item.target, bool(item.enable)] for item in items],
                          ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

    # ---- common-word decision ---------------------------------------------------------------
    def _commit(self, payload: dict, table: str, manager: Any, candidates: list[Any], operation: str,
                *, replace_failed: bool = False) -> dict[str, Any] | None:
        """Save ``candidates`` into ``manager``; returns a ``needs_decision`` result or ``None`` when saved."""
        if table == "proper_nouns":
            snapshot, failed = manager.items, manager.load_failed
            manager.set_items(candidates)
            if replace_failed:
                manager._auto_load_failed = False
            try:
                manager.auto_save()
            except Exception:
                manager.set_items(snapshot)
                manager._auto_load_failed = failed
                raise
            return None
        from core.terms.common_word_risk import rules_digest
        from core.terms.glossary_save import commit_glossary, finalize_save_decision

        target = str(manager.default_path)
        report = self._check(candidates)
        decision = None
        if report.risks or report.status != "complete":
            digest = rules_digest(candidates)
            scope = f"terms:{operation}:{digest}:{target}"
            if "decision_id" not in payload:
                return self._risk_question(report, scope)
            choice = self._decisions.consume(payload["decision_id"], scope)
            if choice == "cancel":
                return {"status": "cancelled"}
            disabled = self._rows_to_disable(payload, report) if choice == "disable" else ()
            decision = finalize_save_decision(candidates, operation, target, initial_report=report,
                                              original_digest=digest, disabled_rows=disabled)
        commit_glossary(manager, candidates, decision, replace_failed=replace_failed)
        return None

    @staticmethod
    def _rows_to_disable(payload: dict, report: Any) -> tuple[int, ...]:
        """E03: the risky rows to switch off - all enabled ones, or the subset the user left unticked."""
        enabled = {r.row_index for r in report.risks if r.enabled}
        chosen = payload.get("disabled_rows")
        if chosen is None:
            return tuple(sorted(enabled))
        if not isinstance(chosen, list) or len(chosen) > len(enabled) \
                or any(type(i) is not int or i not in enabled for i in chosen):
            raise ProtocolError("invalid_argument", "只能关闭风险对话框中列出且仍启用的规则。")
        return tuple(sorted(set(chosen)))

    def _risk_question(self, report: Any, scope: str) -> dict[str, Any]:
        complete = report.status == "complete"
        options = ("disable", "proceed", "cancel") if complete and any(r.enabled for r in report.risks) else ("proceed", "cancel")
        decision = self._decisions.create(scope, options, lifetime=300)
        risks: list[dict[str, Any]] = []
        if complete:
            risks = [{"row_index": r.row_index, "source": r.source, "target": r.target, "enabled": bool(r.enabled),
                      "matched": r.matched_entry, "effect": risk_effect_text(r)} for r in report.risks[:RISK_ROWS_LIMIT]]
        if complete:
            message = f"{len(report.risks)} 条规则的源文本包含常用词，保存后可能把普通句子中的词误替换，或被模型误认为专名。"
            lines = [f"第 {risk.row_index + 1} 行：{risk.source} → {risk.target}（命中词 {risk.matched_entry}"
                     f"{'，已停用' if not risk.enabled else ''}）" for risk in report.risks[:30]]
            if len(report.risks) > 30:
                lines.append(f"…另有 {len(report.risks) - 30} 条")
        else:
            message = "常用词检查未完成，无法判断这些规则是否有风险。"
            lines = [str(report.diagnostic)[:300]] if report.diagnostic else []
        return {"status": "needs_decision", "decision": decision, "kind": "common_words", "message": message,
                "warnings": lines, "labels": {"disable": "关闭风险项并保存",
                                              "proceed": "仍然保存" if complete else "未检查仍然保存"},
                "note": "此选择仅对本次保存有效。",
                "risks": risks, "risks_total": len(report.risks) if complete else 0,
                "risks_complete": complete and len(report.risks) <= RISK_ROWS_LIMIT,
                "lexicon": str(report.lexicon_version or "")[:80]}

    # ---- edits ------------------------------------------------------------------------------
    @staticmethod
    def _text(value: Any, name: str, *, required: bool = False) -> str:
        if not isinstance(value, str) or len(value) > TEXT_LIMIT or "\x00" in value or "\n" in value or "\r" in value:
            raise ProtocolError("invalid_argument", f"{name}必须是不超过 {TEXT_LIMIT} 字符的单行文字。")
        value = value.strip()
        if required and not value:
            raise ProtocolError("invalid_argument", f"{name}不能为空。")
        return value

    def _make(self, table: str, source: str, target: str, enable: bool) -> Any:
        if table == "glossary":
            return Rule(source=source, target=target, enable=enable)
        from subforge_app.proper_noun_manager import ProperNounEntry

        return ProperNounEntry(source=source, target=target, enable=enable)

    def upsert(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        manager = self._manager(payload)
        self._require_writable(manager)
        table = payload["table"]
        source = self._text(payload.get("source"), "原文", required=True)
        target = self._text(payload.get("target", ""), "译文")
        enable = payload.get("enable", True)
        if type(enable) is not bool:
            raise ProtocolError("invalid_argument", "启用状态必须是开关值。")
        items = self._items(table, manager)
        index = payload.get("index")
        if index is not None and (type(index) is not int or not 0 <= index < len(items)):
            raise ProtocolError("invalid_argument", "条目已不存在，请刷新列表。")
        for position, item in enumerate(items):
            if position != index and rule_key(item.source) == rule_key(source):
                raise ProtocolError("duplicate_term", f"已存在同名原文（第 {position + 1} 行）；请直接修改那一行。")
        if index is None:
            if len(items) >= MAX_ROWS:
                raise ProtocolError("terms_limit", f"条目数量已达上限 {MAX_ROWS}。")
            items.append(self._make(table, source, target, enable))
        else:
            items[index] = self._make(table, source, target, enable)
        outcome = self._commit(payload, table, manager, items, "save")
        return outcome or {"status": "saved", **self.state()}

    def delete(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        manager = self._manager(payload)
        self._require_writable(manager)
        table = payload["table"]
        indexes = payload.get("indexes")
        items = self._items(table, manager)
        if not isinstance(indexes, list) or not indexes or any(type(i) is not int or not 0 <= i < len(items) for i in indexes):
            raise ProtocolError("invalid_argument", "请选择要删除的条目。")
        drop = set(indexes)
        kept = [item for i, item in enumerate(items) if i not in drop]
        outcome = self._commit(payload, table, manager, kept, "save")
        return outcome or {"status": "saved", "removed": len(drop), **self.state()}

    def set_enabled(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        manager = self._manager(payload)
        self._require_writable(manager)
        table = payload["table"]
        indexes, enable = payload.get("indexes"), payload.get("enable")
        items = self._items(table, manager)
        if type(enable) is not bool or not isinstance(indexes, list) or not indexes \
                or any(type(i) is not int or not 0 <= i < len(items) for i in indexes):
            raise ProtocolError("invalid_argument", "请选择条目并指定启用或停用。")
        for i in set(indexes):
            items[i] = self._make(table, items[i].source, items[i].target, enable)
        outcome = self._commit(payload, table, manager, items, "save")
        return outcome or {"status": "saved", **self.state()}

    def move(self, payload: dict) -> dict[str, Any]:
        """Move one row; the order of replacement rules is part of their meaning (cascades)."""
        self._require_idle()
        manager = self._manager(payload)
        self._require_writable(manager)
        table = payload["table"]
        items = self._items(table, manager)
        index, direction = payload.get("index"), payload.get("direction")
        if type(index) is not int or not 0 <= index < len(items) or direction not in {"up", "down"}:
            raise ProtocolError("invalid_argument", "无法移动该条目。")
        target = index - 1 if direction == "up" else index + 1
        if not 0 <= target < len(items):
            return {"status": "saved", **self.state()}
        items[index], items[target] = items[target], items[index]
        outcome = self._commit(payload, table, manager, items, "save")
        return outcome or {"status": "saved", "index": target, **self.state()}

    # ---- import / export --------------------------------------------------------------------
    def import_file(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        manager = self._manager(payload)
        table = payload["table"]
        path = payload.get("path")
        mode = payload.get("mode", "replace")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise ProtocolError("invalid_argument", "请选择存在的 JSON 文件。")
        if mode not in {"replace", "append"}:
            raise ProtocolError("invalid_argument", "导入方式只能是替换或追加。")
        if mode == "append":
            self._require_writable(manager)
        try:
            candidates = list(manager.read_items(path))  # reads without touching the live table
        except Exception as error:
            raise ProtocolError("terms_import_failed", f"无法读取术语文件：{str(error)[:200]}") from None
        if mode == "append":
            known = {rule_key(item.source) for item in self._items(table, manager)}
            fresh = [item for item in candidates if rule_key(item.source) not in known]
            skipped = len(candidates) - len(fresh)
            candidates = self._items(table, manager) + fresh
        else:
            skipped = 0
        if len(candidates) > MAX_ROWS:
            raise ProtocolError("terms_limit", f"条目数量超过上限 {MAX_ROWS}。")
        outcome = self._commit(payload, table, manager, candidates, "save", replace_failed=(mode == "replace"))
        if outcome:
            return outcome
        return {"status": "saved", "imported": len(candidates), "skipped_duplicates": skipped, **self.state()}

    def export_file(self, payload: dict) -> dict[str, Any]:
        manager = self._manager(payload)
        table = payload["table"]
        path = payload.get("path")
        fmt = payload.get("format", "table")
        if not isinstance(path, str) or not Path(path).is_absolute() or Path(path).suffix.lower() != ".json":
            raise ProtocolError("invalid_argument", "请选择以 .json 结尾的导出文件位置。")
        if fmt not in {"table", "document"}:
            raise ProtocolError("invalid_argument", "导出格式只能是单表或完整术语文档。")
        tables = self._open()
        rules = list(tables.glossary.rules)
        needs_check = table == "glossary" or fmt == "document"
        decision = None
        if needs_check:
            from core.terms.common_word_risk import rules_digest
            from core.terms.glossary_save import finalize_save_decision

            report = self._check(rules)
            if report.risks or report.status != "complete":
                digest = rules_digest(rules)
                scope = f"terms:export:{digest}:{path}"
                if "decision_id" not in payload:
                    return self._risk_question(report, scope)
                choice = self._decisions.consume(payload["decision_id"], scope)
                if choice == "cancel":
                    return {"status": "cancelled"}
                disabled = self._rows_to_disable(payload, report) if choice == "disable" else ()
                decision = finalize_save_decision(rules, "export", path, initial_report=report, original_digest=digest,
                                                  disabled_rows=disabled)
        try:
            if fmt == "document":
                from core.terms.glossary_save import prepare_rules
                from core.terms.storage import TermsStore

                document = TermsStore._empty_document()
                document["glossary"] = [r.to_dict() for r in prepare_rules(rules, decision)]
                document["proper_nouns"] = [e.to_dict() for e in tables.proper_nouns.entries]
                TermsStore.write_export(document, path)
            elif table == "glossary":
                tables.glossary.export_items(rules, path, decision=decision)
            else:
                tables.proper_nouns.export_items(list(tables.proper_nouns.entries), path)
        except ProtocolError:
            raise
        except Exception as error:
            raise ProtocolError("terms_export_failed", f"导出失败：{str(error)[:200]}") from None
        return {"status": "exported", "path": path}

    # ---- whole-table drafts (E01) -----------------------------------------------------------
    def _draft_row(self, raw: Any, position: int) -> tuple[str, str, bool]:
        if not isinstance(raw, dict):
            raise ProtocolError("invalid_argument", f"第 {position + 1} 行格式无效。")
        source = self._text(raw.get("source", ""), f"第 {position + 1} 行原文")
        target = self._text(raw.get("target", ""), f"第 {position + 1} 行译文")
        enable = raw.get("enable", True)
        if type(enable) is not bool:
            raise ProtocolError("invalid_argument", f"第 {position + 1} 行的启用状态必须是开关值。")
        return source, target, enable

    def stage_rows(self, payload: dict) -> dict[str, Any]:
        """Receive one chunk of a whole-table draft; nothing is saved until ``terms.replace_table``."""
        self._require_idle()
        manager = self._manager(payload)
        self._require_writable(manager)
        table = payload["table"]
        staging_id, offset, rows = payload.get("staging_id"), payload.get("offset", 0), payload.get("rows")
        if not isinstance(staging_id, str) or not 1 <= len(staging_id) <= 64 or type(offset) is not int \
                or offset < 0 or not isinstance(rows, list) or len(rows) > STAGE_CHUNK:
            raise ProtocolError("invalid_argument", f"草稿分块无效：每块最多 {STAGE_CHUNK} 行。")
        stage = self._staging.get(table)
        if offset == 0 and (stage is None or stage["id"] != staging_id):
            stage = self._staging[table] = {"id": staging_id, "rows": []}
        if stage is None or stage["id"] != staging_id or offset != len(stage["rows"]):
            raise ProtocolError("staging_out_of_order", "草稿分块顺序不对，请重新保存。")
        if len(stage["rows"]) + len(rows) > MAX_ROWS:
            raise ProtocolError("terms_limit", f"条目数量超过上限 {MAX_ROWS}。")
        parsed = [self._draft_row(raw, offset + i) for i, raw in enumerate(rows)]
        stage["rows"].extend(parsed)
        return {"staged": len(stage["rows"])}

    def replace_table(self, payload: dict) -> dict[str, Any]:
        """Save the staged draft as the whole table (E01: one OK / one cancel for a batch of edits)."""
        self._require_idle()
        manager = self._manager(payload)
        self._require_writable(manager)
        table = payload["table"]
        stage = self._staging.get(table)
        count, expected = payload.get("count"), payload.get("expected_digest")
        if stage is None or stage["id"] != payload.get("staging_id") or type(count) is not int \
                or count != len(stage["rows"]):
            raise ProtocolError("staging_incomplete", "草稿尚未完整发送，请重新保存。")
        if isinstance(expected, str) and expected != self._table_digest(self._items(table, manager)):
            self._staging.pop(table, None)
            raise ProtocolError("revision_conflict", "术语表已被其它操作修改，请取消草稿并重新载入。", actions=("refresh",))
        for position, (source, _target, _enable) in enumerate(stage["rows"]):
            if not source:
                raise ProtocolError("invalid_argument", f"第 {position + 1} 行原文为空：请填写或删除该行。")
        items = [self._make(table, source, target, enable) for source, target, enable in stage["rows"]]
        outcome = self._commit(payload, table, manager, items, "save")
        if outcome is not None:
            if outcome.get("status") == "cancelled":
                self._staging.pop(table, None)
            return outcome
        self._staging.pop(table, None)
        kept = self._items(table, manager)
        return {"status": "saved", "saved": len(kept), "digest": self._table_digest(kept), **self.state()}

    def import_preview(self, payload: dict) -> dict[str, Any]:
        """Read an import file without touching the live table; the draft page pulls its rows."""
        self._require_idle()
        manager = self._manager(payload)
        table = payload["table"]
        path = payload.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise ProtocolError("invalid_argument", "请选择存在的 JSON 文件。")
        try:
            items = list(manager.read_items(path))
        except Exception as error:
            raise ProtocolError("terms_import_failed", f"无法读取术语文件：{str(error)[:200]}") from None
        if len(items) > MAX_ROWS:
            raise ProtocolError("terms_limit", f"条目数量超过上限 {MAX_ROWS}。")
        import_id = uuid.uuid4().hex
        rows = [{"source": item.source, "target": item.target, "enable": bool(item.enable)} for item in items]
        self._imports[table] = {"id": import_id, "rows": rows}
        return {"import_id": import_id, "total": len(rows), **self._import_page(table, import_id, 0, 500)}

    def _import_page(self, table: str, import_id: Any, offset: Any, limit: Any) -> dict[str, Any]:
        entry = self._imports.get(table)
        if entry is None or entry["id"] != import_id:
            raise ProtocolError("import_expired", "导入内容已失效，请重新选择文件。")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
            raise ProtocolError("invalid_argument", "分页参数无效。")
        rows = entry["rows"][offset:offset + limit]
        return {"offset": offset, "rows": rows, "has_more": offset + len(rows) < len(entry["rows"])}

    def import_rows(self, payload: dict) -> dict[str, Any]:
        table = payload.get("table")
        if table not in TABLES:
            raise ProtocolError("invalid_argument", "请选择字段替换表或专有名词表。")
        return {"table": table, **self._import_page(table, payload.get("import_id"), payload.get("offset", 0),
                                                    payload.get("limit", 500))}

    # ---- presets ----------------------------------------------------------------------------
    def _activate(self, preset_id: str) -> None:
        tables = self._catalog_obj().open(preset_id)  # load first: a broken preset must not become current
        self._settings.set_values({"current_term_preset_id": preset_id})
        self._tables, self._tables_id, self._load_error = tables, preset_id, ""

    def preset_activate(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        preset_id = payload.get("preset_id")
        if not isinstance(preset_id, str) or not any(p.id == preset_id for p in self._catalog_obj().list()):
            raise ProtocolError("invalid_argument", "术语预设不存在。")
        try:
            self._activate(preset_id)
        except Exception as error:
            raise ProtocolError("preset_failed", f"预设切换失败：{str(error)[:200]}") from None
        return {"status": "saved", **self.state()}

    def preset_create(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        name = self._text(payload.get("name"), "预设名称", required=True)
        try:
            preset = self._catalog_obj().create(name)
            self._activate(preset.id)
        except Exception as error:
            raise ProtocolError("preset_failed", f"新建失败：{str(error)[:200]}") from None
        return {"status": "saved", **self.state()}

    def preset_copy(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        name = self._text(payload.get("name"), "预设名称", required=True)
        catalog = self._catalog_obj()
        tables = self._open()
        try:
            catalog.validate_creation(name, tables)
        except Exception as error:
            raise ProtocolError("preset_failed", f"复制失败：{str(error)[:200]}") from None
        rules = list(tables.glossary.rules)
        report = self._check(rules)
        decision = None
        if report.risks or report.status != "complete":
            from core.terms.common_word_risk import rules_digest
            from core.terms.glossary_save import finalize_save_decision

            digest = rules_digest(rules)
            target = catalog.copy_target(name)
            scope = f"terms:copy:{digest}:{target}"
            if "decision_id" not in payload:
                return self._risk_question(report, scope)
            choice = self._decisions.consume(payload["decision_id"], scope)
            if choice == "cancel":
                return {"status": "cancelled"}
            disabled = self._rows_to_disable(payload, report) if choice == "disable" else ()
            decision = finalize_save_decision(rules, "copy", target, initial_report=report, original_digest=digest,
                                              disabled_rows=disabled)
        try:
            preset = catalog.create(name, tables, risk_decision=decision)
            self._activate(preset.id)
        except Exception as error:
            raise ProtocolError("preset_failed", f"复制失败：{str(error)[:200]}") from None
        return {"status": "saved", **self.state()}

    def preset_rename(self, payload: dict) -> dict[str, Any]:
        self._require_idle()
        preset_id = payload.get("preset_id") or self._current_id()
        name = self._text(payload.get("name"), "预设名称", required=True)
        try:
            self._catalog_obj().rename(preset_id, name)
        except Exception as error:
            raise ProtocolError("preset_failed", f"重命名失败：{str(error)[:200]}") from None
        return {"status": "saved", **self.state()}

    def preset_delete(self, payload: dict) -> dict[str, Any]:
        from core.terms.presets import DEFAULT_PRESET_ID

        self._require_idle()
        preset_id = payload.get("preset_id")
        if not isinstance(preset_id, str) or preset_id == DEFAULT_PRESET_ID:
            raise ProtocolError("invalid_argument", "默认预设不能删除。")
        try:
            if preset_id == self._current_id():
                self._activate(DEFAULT_PRESET_ID)  # leave it first, like the Qt window
            self._catalog_obj().delete(preset_id)
        except Exception as error:
            raise ProtocolError("preset_failed", f"删除失败：{str(error)[:200]}") from None
        return {"status": "saved", **self.state()}
