"""Local subtitle check ("检查字幕与人名") for the WinUI host (T04-T06).

The rules are the product's own ``core.subtitle_checks`` (duplicate cues, repeated words, spelling with the
installed Hunspell dictionaries). This domain only owns the thread, the cancellation and the bounded result
view; it never reads a file other than through ``core.subtitle_checks`` and never uses the network.

* The check runs on the document as it is in memory (replacement rules, merged/deleted rows) and the
  result is bound to a digest of that content: if the document changed meanwhile the result is marked stale.
* ``subtitles.dictionaries`` lists the installed dictionaries and the saved selection; the selection itself is
  the shared ``spell_dictionary_ids`` setting (saved through ``settings.update``).
* ``subtitles.add_term`` sends a confirmed word to the glossary or the proper-noun table through the terms
  domain's own ``terms.upsert`` (so the common-word decision applies unchanged).
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from typing import Any

from subforge_app.frontend_bridge.protocol import ProtocolError

from .routing import DomainRegistration
from .workspace import DocumentWorkspace

logger = logging.getLogger(__name__)

MAX_ROWS_PER_TAB = 1000
TEXT_LIMIT = 400
SUGGESTION_LIMIT = 8


def _clip(text: str, limit: int = TEXT_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


class SubtitleCheckDomain:
    def __init__(
        self,
        *,
        workspace: DocumentWorkspace,
        settings_values: Callable[[], dict],
        terms_loader: Callable[[str], tuple[Any, Any]],
        terms_call: Callable[[str, dict], dict],
        word_lists_builder: Callable[..., Any] | None = None,
        dictionary_lister: Callable[[], list[dict[str, str]]] | None = None,
    ) -> None:
        self._workspace = workspace
        self._settings_values = settings_values
        self._terms_loader = terms_loader
        self._terms_call = terms_call
        self._build_word_lists = word_lists_builder
        self._list_dictionaries = dictionary_lister
        self._events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._cancellation: Any = None
        self._generation = 0
        self._status = "idle"
        self._message = ""
        self._document_id = ""
        self._title = ""
        self._digest = ""
        self._result: dict[str, Any] = {}
        self._word_lists: Any = None
        self._dirty = False

    def registration(self) -> DomainRegistration:
        methods = {
            "subtitles.check_state": self.state, "subtitles.check": self.check, "subtitles.check_stop": self.stop_check,
            "subtitles.suggest": self.suggest, "subtitles.add_term": self.add_term,
            "subtitles.dictionaries": self.dictionaries,
        }
        return DomainRegistration(
            name="subtitle_check", prefixes=("subtitles.",), methods=methods,
            side_effect_methods=frozenset({"subtitles.check", "subtitles.check_stop", "subtitles.add_term"}),
            tick=self.tick, stop=self.stop, close=lambda timeout: self.stop(), busy=lambda: self._status == "running",
        )

    # ---- views ----------------------------------------------------------------------------
    def state(self, payload: dict | None = None) -> dict[str, Any]:
        return {"status": self._status, "message": self._message, "document_id": self._document_id,
                "title": self._title, **self._result}

    def dictionaries(self, payload: dict | None = None) -> dict[str, Any]:
        lister = self._list_dictionaries or self._default_dictionaries
        try:
            installed = lister()
        except Exception as error:
            logger.warning("词典列表读取失败: %s", type(error).__name__)
            installed = []
        selected = self._settings_values().get("spell_dictionary_ids", ["en_US"])
        return {"installed": installed, "selected": [item for item in selected if isinstance(item, str)]}

    @staticmethod
    def _default_dictionaries() -> list[dict[str, str]]:
        from core.subtitle_checks import discover_hunspell

        candidates, _diagnostics = discover_hunspell()
        return [{"id": item.dictionary_id, "label": item.dictionary_id} for item in candidates]

    # ---- run ------------------------------------------------------------------------------
    def _idle(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise ProtocolError("task_running", "字幕检查正在进行，请先停止或等待完成。")

    def check(self, payload: dict) -> dict[str, Any]:
        from core.subtitle_checks import CancellationToken, CheckConfig, SubtitleChecker, SubtitleSnapshot

        self._idle()
        document_id = payload.get("document_id", self._workspace.active_document_id)
        entry = self._workspace.get(document_id)
        document = entry.document
        if not document.subtitles:
            raise ProtocolError("nothing_to_check", "当前文件没有可检查的字幕。")
        values = self._settings_values()
        snapshot = SubtitleSnapshot.from_subtitles(
            entry.path, document.subtitles, source_language=str(values.get("source_lang", "")),
            target_language=str(values.get("target_lang", "")))
        _glossary, proper_nouns = self._terms_loader(str(values.get("current_term_preset_id", "")))
        names = [str(item.source) for item in getattr(proper_nouns, "entries", []) or []]
        ids = tuple(item for item in values.get("spell_dictionary_ids", ["en_US"]) if isinstance(item, str)) or ("en_US",)
        self._generation += 1
        generation = self._generation
        token = CancellationToken()
        self._cancellation = token
        self._status, self._message = "running", "正在检查字幕与人名（本地）…"
        self._document_id, self._title, self._digest = entry.document_id, entry.title, snapshot.document_digest
        self._result, self._word_lists = {}, None
        builder = self._build_word_lists
        config = CheckConfig()

        def work() -> None:
            try:
                lists = builder if builder is not None else None
                if lists is None:
                    from core.subtitle_checks import build_word_lists

                    word_lists = build_word_lists(project_names=names, check_spelling=config.check_spelling,
                                                  dictionary_ids=ids, cancellation=token)
                else:
                    word_lists = builder(project_names=names, check_spelling=config.check_spelling,
                                         dictionary_ids=ids, cancellation=token)
                if token.cancelled:
                    self._events.put(("cancelled", generation))
                    return
                report = SubtitleChecker(word_lists).check(snapshot, config, token)
                if report.cancelled:
                    self._events.put(("cancelled", generation))
                    return
                self._events.put(("done", generation, report, word_lists, snapshot.document_digest))
            except Exception as error:
                logger.warning("字幕检查失败: %s", type(error).__name__)
                self._events.put(("error", generation, f"字幕检查失败（{type(error).__name__}）。"))

        self._thread = threading.Thread(target=work, name="subtitle-check", daemon=True)
        self._thread.start()
        self._dirty = True
        return self.state()

    def stop_check(self, payload: dict | None = None) -> dict[str, Any]:
        if self._thread is None or not self._thread.is_alive() or self._cancellation is None:
            raise ProtocolError("task_not_found", "当前没有正在进行的字幕检查。")
        self._cancellation.cancel()
        self._status, self._message = "stopping", "正在停止字幕检查…"
        self._dirty = True
        return self.state()

    def _digest_now(self) -> str:
        from core.subtitle_checks import SubtitleSnapshot

        entry = self._workspace._documents.get(self._document_id)
        if entry is None:
            return ""
        return SubtitleSnapshot.from_subtitles(entry.path, entry.document.subtitles).document_digest

    def _view(self, report: Any) -> dict[str, Any]:
        document_id = self._document_id
        entry = self._workspace._documents.get(document_id)
        positions = entry.document.id_to_row if entry is not None else {}

        def row(cue_id: int) -> str:
            return f"{document_id}:{cue_id}"

        def number(cue_id: int) -> int:
            return positions.get(cue_id, -1) + 1

        duplicates = [{"cue_id": item.cue_id, "number": number(item.cue_id), "row_id": row(item.cue_id), "text": _clip(item.text),
                       "term_text": _clip(item.default_term_text)} for item in report.duplicate_cues]
        doubles = [{"cue_id": item.cue_id, "number": number(item.cue_id), "row_id": row(item.cue_id), "words": list(item.words),
                    "text": _clip(item.text), "term_text": _clip(item.default_term_text)} for item in report.double_words]
        spelling = [{"key": item.key, "word": _clip(item.first_surface, 80), "count": item.count,
                     "cue_ids": list(item.cue_ids[:20]), "number": number(item.cue_ids[0]) if item.cue_ids else 0,
                     "row_id": row(item.cue_ids[0]) if item.cue_ids else "",
                     "samples": [_clip(sample) for sample in item.samples[:3]], "term_text": _clip(item.default_term_text, 80),
                     "suggestions": list(item.suggestions[:SUGGESTION_LIMIT])} for item in report.spelling]
        return {
            "counts": {"duplicate_cues": len(duplicates), "double_words": len(doubles), "spelling": len(spelling)},
            "duplicate_cues": duplicates[:MAX_ROWS_PER_TAB], "double_words": doubles[:MAX_ROWS_PER_TAB],
            "spelling": spelling[:MAX_ROWS_PER_TAB],
            "truncated": any(len(items) > MAX_ROWS_PER_TAB for items in (duplicates, doubles, spelling)),
            "diagnostics": [{"level": str(item.level), "message": _clip(str(item.message), 200)} for item in report.diagnostics[:20]],
        }

    def tick(self) -> list[dict[str, Any]]:
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            if event[1] != self._generation:
                continue
            self._dirty = True
            if event[0] == "done":
                _tag, _generation, report, word_lists, digest = event
                if self._digest_now() != digest:
                    self._status, self._message, self._result = "stale", "检查期间字幕内容发生变化，结果已作废，请重新检查。", {}
                else:
                    self._status, self._message = "done", "检查完成。"
                    self._result = self._view(report)
                    self._word_lists = word_lists
            elif event[0] == "cancelled":
                self._status, self._message, self._result = "cancelled", "字幕检查已取消。", {}
            else:
                self._status, self._message, self._result = "error", event[2], {}
        # A finished result is stale as soon as the document's content differs from what was checked.
        if self._status == "done" and self._digest_now() != self._digest:
            self._status, self._message, self._dirty = "stale", "字幕内容已变化，结果可能过期，请重新检查。", True
        if self._dirty:
            self._dirty = False
            return [{"event": "subtitles.check_changed", "critical": True, "payload": self.state()}]
        return []

    def stop(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            if self._cancellation is not None:
                self._cancellation.cancel()
            return False
        return True

    # ---- on demand ---------------------------------------------------------------------------
    def suggest(self, payload: dict) -> dict[str, Any]:
        word = payload.get("word")
        if not isinstance(word, str) or not word.strip() or len(word) > 80:
            raise ProtocolError("invalid_argument", "请选择要求取拼写建议的词。")
        lists = self._word_lists
        if lists is None:
            return {"word": word, "suggestions": []}
        try:
            suggestions = [str(item) for item in lists.suggest(word)][:SUGGESTION_LIMIT]
        except Exception as error:  # a broken dictionary must not block adding a word by hand
            logger.warning("取拼写建议失败: %s", type(error).__name__)
            suggestions = []
        return {"word": word, "suggestions": suggestions}

    def add_term(self, payload: dict) -> dict[str, Any]:
        """Add or update one confirmed entry (T06); common-word decisions pass through to ``terms.upsert``."""
        from core.terms.matching import rule_key

        table = payload.get("table")
        if table not in {"glossary", "proper_nouns"}:
            raise ProtocolError("invalid_argument", "请选择字段替换表或专有名词表。")
        source = payload.get("source")
        target = payload.get("target", "")
        if not isinstance(source, str) or not source.strip() or len(source) > 500 or not isinstance(target, str) or len(target) > 500:
            raise ProtocolError("invalid_argument", "请填写原文，原文与译文都不能超过 500 个字符。")
        source = source.strip()
        listing = self._terms_call("terms.list", {"table": table, "query": source, "limit": 500})
        existing = next((row for row in listing.get("rows", []) if rule_key(row["source"]) == rule_key(source)), None)
        request: dict[str, Any] = {"table": table, "source": source, "target": target}
        if "decision_id" in payload:
            request["decision_id"] = payload["decision_id"]
        if existing is not None:
            request["index"] = existing["index"]
            request["enable"] = bool(existing.get("enable", True))
        result = self._terms_call("terms.upsert", request)
        return {**result, "created": existing is None, "table": table, "source": source}
