"""Translation workspace domain: documents, runs, stop, export, workspace snapshot.

This is the real P3 business path. It does not re-implement translation: a run
freezes a ``TranslationRunSnapshot`` from the saved settings and API config, freezes
one ``TranslationInput`` per document, and hands both to the product's own
``BatchTranslateWorker`` through :mod:`qt_adapters.translation_runner`. Worker results
come back as plain tuples through a queue; only :meth:`TranslationDomain.tick`
(host thread) applies them to the authoritative documents, and only for rows the user
did not edit meanwhile.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.redaction import redact_text
from core.subtitles.model import TranslationInput
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.progress_events import TERMINAL_PHASES, TranslationProgress
from subforge_app.translator import unpack_batch_payload

from .decisions import DecisionRegistry
from .qt_adapters.translation_runner import BatchTranslationRunner, RunSpec
from .routing import DomainRegistration
from .tasks import TERMINAL_STATES, Task, TaskRegistry
from .translation_config import build_post_process, build_run_snapshot, source_rules_for
from .workspace import DocumentWorkspace, WorkspaceDocument, WorkspaceStore, path_key
from .workspace_export import ExportService

logger = logging.getLogger(__name__)

AUTOSAVE_INTERVAL_SECONDS = 30.0
CHECKPOINT_INTERVAL_SECONDS = 2.0
EVENTS_PER_TICK = 500
MAX_REPORTED_ROW_IDS = 2000
MAX_START_ROWS = 5000
TASK_KIND = "translation"

STATUS_LABELS = {"waiting": "等待", "running": "翻译中", "success": "完成", "incomplete": "有未译行",
                 "stopped": "已停止", "error": "失败", "paused": "已暂停"}


def _safe_text(value: object, limit: int = 600) -> str:
    """Credential-free, bounded text for UI/log use."""
    try:
        text = redact_text(str(value))
    except Exception:
        text = "（详情已隐藏）"
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def default_terms_loader(preset_id: str, catalog: Any = None) -> tuple[Any, Any]:
    """Glossary and proper-noun tables of the current preset, like the Qt window."""
    from core.terms.presets import DEFAULT_PRESET_ID, TermPresetCatalog

    catalog = catalog if catalog is not None else TermPresetCatalog()
    for candidate in dict.fromkeys([preset_id or DEFAULT_PRESET_ID, DEFAULT_PRESET_ID]):
        try:
            tables = catalog.open(candidate)
            return tables.glossary, tables.proper_nouns
        except ValueError:
            logger.warning("术语预设无法加载，改用默认预设或不使用术语表")
    return None, None


@dataclass
class _RunDoc:
    entry: WorkspaceDocument
    path: str
    targets: set[int]
    manual: set[int] = field(default_factory=set)
    status: str = "waiting"
    settled: int = 0
    failed: int = 0
    missing: int = 0
    error: str = ""
    replace_existing: bool = False
    paused: bool = False
    operation_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class _Run:
    task: Task
    snapshot: Any
    scope: str
    mode: str
    docs: dict[str, _RunDoc]
    events: "queue.SimpleQueue[tuple]" = field(default_factory=queue.SimpleQueue)
    runner: Any = None
    log_tail: deque = field(default_factory=lambda: deque(maxlen=40))
    errors: list[dict[str, Any]] = field(default_factory=list)
    stop_requested: bool = False
    worker_stopped: bool = False
    thread_finished: bool = False
    fatal_error: str = ""
    started_at: float = field(default_factory=time.monotonic)
    #: When the runner first reported "not running" without a finished event (see ``tick``).
    idle_since: float | None = None
    #: Results of the automatic export (T10-T12): ``{title, ok, path|message}``.
    exports: list = field(default_factory=list)
    #: Batch checkpoint state (T13): the workspace snapshot is saved after batches while the run's
    #: ``resume_enabled`` is on; a failed save is reported and retried.
    checkpoint: dict = field(default_factory=lambda: {"ok": True, "saved": 0, "message": ""})
    checkpoint_due: bool = False
    last_checkpoint: float = 0.0


class TranslationDomain:
    """Registered with the production service via :meth:`registration`."""

    def __init__(
        self,
        *,
        workspace: DocumentWorkspace,
        settings_values: Callable[[], dict],
        api_config: Callable[[], Any],
        tasks: TaskRegistry,
        decisions: DecisionRegistry,
        accepts_tasks: Callable[[], bool],
        runner_factory: Callable[[Callable[[tuple], None]], Any] = BatchTranslationRunner,
        terms_loader: Callable[[str], tuple[Any, Any]] = default_terms_loader,
        store: WorkspaceStore | None = None,
        clock: Callable[[], float] = time.monotonic,
        video_matcher: Callable[[str], Any] | None = None,
        translated_title_for: Callable[[str], str] | None = None,
        on_exported: Callable[[str, str, str], None] | None = None,
        package_exporter: Callable[[dict], Any] | None = None,
        on_relocated: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self.workspace = workspace
        self._settings_values = settings_values
        self._api_config = api_config
        self.tasks = tasks
        self.decisions = decisions
        self._accepts_tasks = accepts_tasks
        self._runner_factory = runner_factory
        self._terms_loader = terms_loader
        self.store = store
        self._clock = clock
        self._video_matcher = video_matcher
        self._translated_title_for = translated_title_for
        self._on_exported = on_exported
        self.exporter = ExportService(
            workspace, decisions,
            options=lambda: {key: self._settings_values().get(key) for key in ("translate_filename", "batch_pack_export")},
            title_stem=self._title_stem, package_exporter=package_exporter, on_exported=self._exported,
            on_relocated=on_relocated)
        self._link_events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._link_tokens: dict[str, int] = {}
        self._link_sequence = 0
        self._pending_refresh = False
        self._run: _Run | None = None
        self._failed_checkpoint_run: _Run | None = None
        self._pending_events: list[dict[str, Any]] = []
        self._finished_payloads: "dict[str, dict]" = {}
        self._dirty = False
        self._last_save = clock()
        self.restore_notes: list[str] = []

    # ---- registration ---------------------------------------------------------------------
    def registration(self) -> DomainRegistration:
        methods = {
            "documents.import_files": self.import_files,
            "documents.list": self.workspace.list_documents,
            "documents.activate": self.workspace.set_active,
            "documents.rows": self.workspace.rows,
            "documents.edit": self.edit,
            "documents.undo": self.undo,
            "documents.redo": self.redo,
            "documents.close": self.close_document,
            "documents.export": self.exporter.export,
            "documents.import_folder": self.import_folder,
            "documents.merge_rows": self.merge_rows,
            "documents.delete_rows": self.delete_rows,
            "documents.records": self.workspace.records,
            "documents.restore_record": self.restore_record,
            "documents.discard_records": self.discard_records,
            "documents.clear_finished": self.clear_finished,
            "documents.resolve_source": self.resolve_source,
            "documents.link_video": self.link_video,
            "documents.relink_video": self.relink_video,
            "documents.refresh_derived": self.refresh_derived,
            "translation.start": self.start,
            "translation.stop": self.stop_request,
            "translation.append": self.append_documents,
            "translation.prioritize": self.prioritize,
            "translation.pause": self.pause,
            "translation.retry_checkpoint": self.retry_checkpoint,
        }
        return DomainRegistration(
            name="translation",
            prefixes=("documents.", "translation."),
            methods=methods,
            side_effect_methods=frozenset({
                "documents.import_files", "documents.edit", "documents.undo", "documents.redo",
                "documents.close", "documents.export", "translation.start", "translation.stop",
                "documents.import_folder", "documents.merge_rows", "documents.delete_rows",
                "documents.restore_record", "documents.discard_records", "documents.clear_finished",
                "documents.resolve_source", "documents.link_video", "documents.relink_video",
                "documents.refresh_derived", "translation.append", "translation.prioritize",
                "translation.pause", "translation.retry_checkpoint",
            }),
            tick=self.tick,
            bootstrap=self.bootstrap,
            stop=self.stop,
            save=self.save,
            close=self.close,
            busy=lambda: self._run is not None,
            task_cancel={TASK_KIND: self.cancel_task},
            task_describe={TASK_KIND: self.describe_task},
        )

    # ---- restore / save -------------------------------------------------------------------
    def restore(self) -> None:
        if self.store is None:
            return
        try:
            data = self.store.load()
        except OSError:
            self.restore_notes.append("无法读取上次的工作区快照，已从空白开始。")
            return
        if data is not None:
            self.restore_notes.extend(self.workspace.restore(data))

    def save(self) -> None:
        if self.store is None:
            return
        if len(self.workspace) == 0 and not self.workspace.record_views():
            self.store.delete()
        else:
            self.store.save(self.workspace.snapshot())
        self._dirty = False
        self._last_save = self._clock()

    def _autosave(self) -> None:
        if not self._dirty or self.store is None or self._clock() - self._last_save < AUTOSAVE_INTERVAL_SECONDS:
            return
        # "Save translation progress" off (T13): nothing is written in the background; the orderly close
        # and an explicit stop still save the workspace.
        if not self._settings_values().get("translation_resume_enabled", True):
            return
        try:
            self.save()
        except Exception as error:
            self._last_save = self._clock()  # retry after one more interval
            logger.warning("工作区自动保存失败: %s", type(error).__name__)

    def bootstrap(self) -> dict[str, Any]:
        return {
            "documents": [item.summary() for item in self.workspace.documents()],
            "active_document_id": self.workspace.active_document_id,
            "restore_notes": list(self.restore_notes),
            "running": self._run is not None,
            "task": self._payload(self._run) if self._run is not None else None,
        }

    # ---- documents ------------------------------------------------------------------------
    def import_files(self, payload: dict) -> dict:
        result = self.workspace.import_files(payload)
        if result["imported"]:
            self._dirty = True
            self._link_documents([item["document_id"] for item in result["imported"]])
        return result

    def import_folder(self, payload: dict) -> dict:
        result = self.workspace.import_folder(payload)
        if result["imported"]:
            self._dirty = True
            self._link_documents([item["document_id"] for item in result["imported"]])
        return result

    def close_document(self, payload: dict) -> dict:
        result = self.workspace.close_document(payload)
        self._link_tokens.pop(str(payload.get("document_id")), None)
        self._dirty = True
        return result

    # ---- records, structure edits and source identity (T02, T03, T07, T14) ---------------------
    def _current_terms(self) -> tuple[Any, Any, dict]:
        values = self._settings_values()
        glossary, proper_nouns = self._terms_loader(str(values.get("current_term_preset_id", "")))
        return glossary, proper_nouns, values

    def _source_rules(self) -> list:
        glossary, proper_nouns, values = self._current_terms()
        return source_rules_for(build_run_snapshot(values, self._api_config(), glossary, proper_nouns))

    def merge_rows(self, payload: dict) -> dict:
        result = self.workspace.merge_rows(payload, self._source_rules())
        self._dirty = True
        return result

    def delete_rows(self, payload: dict) -> dict:
        result = self.workspace.delete_rows(payload, self._source_rules())
        self._dirty = True
        return result

    def restore_record(self, payload: dict) -> dict:
        result = self.workspace.restore_record(payload)
        self._dirty = True
        self._link_documents([result["restored"]["document_id"]])
        return result

    def discard_records(self, payload: dict) -> dict:
        result = self.workspace.discard_records(payload)
        self._dirty = True
        return result

    def clear_finished(self, payload: dict) -> dict:
        result = self.workspace.clear_finished(payload)
        self._dirty = True
        return result

    def resolve_source(self, payload: dict) -> dict:
        result = self.workspace.resolve_source(payload)
        self._dirty = True
        return result

    # ---- subtitle -> source video link (T15) ----------------------------------------------------
    def _title_stem(self, entry: WorkspaceDocument) -> str | None:
        """``{translated title}_{source stem}`` from the submission's translated title of the linked video."""
        link = entry.video_link or {}
        video = link.get("video_path") if link.get("state") == "linked" else ""
        if not video or self._translated_title_for is None:
            return None
        from subforge_app.filename_translator import translation_stem_from_title

        safe = translation_stem_from_title(self._translated_title_for(str(video)) or "")
        return f"{safe}_{Path(entry.path).stem}" if safe else None

    def _exported(self, entry: WorkspaceDocument, path: str) -> None:
        link = entry.video_link or {}
        if self._on_exported is not None and link.get("state") == "linked" and link.get("video_path"):
            self._on_exported(str(link["video_path"]), path, entry.path)

    def _link_documents(self, document_ids: list[str]) -> None:
        matcher = self._video_matcher
        if matcher is None:
            return
        for document_id in document_ids:
            entry = self.workspace._documents.get(document_id)
            if entry is None or not entry.path or (entry.video_link or {}).get("state") == "linked":
                continue
            self._link_sequence += 1
            token = self._link_sequence
            self._link_tokens[document_id] = token
            entry.video_link = {"state": "pending", "video_path": "", "candidates": [], "detail": ""}
            path = entry.path

            def work(document_id=document_id, token=token, path=path) -> None:
                try:
                    result = matcher(path)
                    state = str(getattr(result, "state", "not_found"))
                    candidates = [str(item.path) for item in getattr(result, "candidates", ())][:20]
                    self._link_events.put((document_id, token, state, candidates, ""))
                except Exception as error:
                    self._link_events.put((document_id, token, "error", [], type(error).__name__))

            threading.Thread(target=work, name="subtitle-video-link", daemon=True).start()

    def _drain_links(self) -> list[dict[str, Any]]:
        changed: list[dict[str, Any]] = []
        while True:
            try:
                document_id, token, state, candidates, detail = self._link_events.get_nowait()
            except queue.Empty:
                break
            entry = self.workspace._documents.get(document_id)
            if entry is None or self._link_tokens.get(document_id) != token:
                continue
            video = candidates[0] if state == "linked" and candidates else ""
            entry.video_link = {"state": state if state != "cancelled" else "not_found", "video_path": video,
                                "candidates": candidates, "detail": detail}
            changed.append(entry.summary())
        if changed:
            self._dirty = True
        return [{"event": "documents.changed", "payload": {"documents": changed}}] if changed else []

    def link_video(self, payload: dict) -> dict:
        """Choose one of the candidate videos of an ambiguous subtitle."""
        entry = self.workspace.get(payload.get("document_id"))
        choice = payload.get("video_path")
        link = entry.video_link or {}
        if not isinstance(choice, str) or choice not in link.get("candidates", []):
            raise ProtocolError("invalid_argument", "请选择候选列表中的视频。")
        entry.video_link = {**link, "state": "linked", "video_path": choice, "detail": ""}
        self._dirty = True
        return {"document": entry.summary()}

    def relink_video(self, payload: dict) -> dict:
        """Search again (the previous choice is forgotten)."""
        entry = self.workspace.get(payload.get("document_id"))
        entry.video_link = None
        self._link_documents([entry.document_id])
        self._dirty = True
        return {"document": entry.summary()}

    def _note_manual(self, entry: WorkspaceDocument, result: dict) -> None:
        run = self._run
        if run is None:
            return
        item = run.docs.get(path_key(entry.path))
        if item is not None and isinstance(result.get("row"), dict):
            item.manual.add(int(result["row"]["subtitle_id"]))

    def edit(self, payload: dict) -> dict:
        entry = self.workspace.get(payload.get("document_id"))
        result = self.workspace.edit(payload)
        self._note_manual(entry, result)
        self._dirty = True
        return result

    def undo(self, payload: dict) -> dict:
        entry = self.workspace.get(payload.get("document_id"))
        result = self.workspace.undo(payload)
        self._note_manual(entry, result)
        self._dirty = True
        return result

    def redo(self, payload: dict) -> dict:
        entry = self.workspace.get(payload.get("document_id"))
        result = self.workspace.redo(payload)
        self._note_manual(entry, result)
        self._dirty = True
        return result

    # ---- start ----------------------------------------------------------------------------
    def start(self, payload: dict) -> dict:
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能启动新任务。")
        if self._run is not None or self.tasks.active():
            raise ProtocolError("task_running", "已有翻译任务正在运行，请先等待或停止。")
        scope = payload.get("scope", "current")
        mode = payload.get("mode", "continue")
        if scope not in {"current", "all", "rows", "documents"} or mode not in {"continue", "retranslate"}:
            raise ProtocolError("invalid_argument", "未知的翻译范围或模式。")
        api = self._api_config()
        if not api.is_ready():
            raise ProtocolError("api_not_configured", "尚未配置 API（服务商、地址和模型），请先到设置页填写。", actions=("open_settings",))
        entries, row_ids = self._resolve_targets(payload, scope, mode)
        values = self._settings_values()
        glossary, proper_nouns = self._terms_loader(str(values.get("current_term_preset_id", "")))
        snapshot = build_run_snapshot(values, api, glossary, proper_nouns)
        mode = self._run_gates(payload, scope, mode, entries, snapshot, values)
        if isinstance(mode, dict):
            return mode  # a decision is needed (or the user cancelled)

        rules = source_rules_for(snapshot)
        docs: dict[str, _RunDoc] = {}
        inputs: dict[str, TranslationInput] = {}
        to_clear: list[WorkspaceDocument] = []
        cleared: dict[str, list[int]] = {}
        changed_source: dict[str, list[int]] = {}
        for entry in entries:
            document = entry.document
            source_changed = document.apply_source_rules(rules)
            if source_changed:
                changed_source[entry.document_id] = source_changed
                for sub_id in source_changed:
                    entry.row_state(sub_id).revision += 1
                entry.revision += 1
            if scope == "rows":
                ids = row_ids[entry.document_id]
                task_input = TranslationInput.for_operation(document, action="selected_retranslate", target_ids=ids)
                targets = set(ids)
            elif mode == "retranslate":
                to_clear.append(entry)
                task_input = TranslationInput.from_document(document, include_existing=False)
                targets = {item.id for item in document.subtitles}
            else:
                untranslated = document.untranslated_ids()
                selected = untranslated if document.translated_count() and untranslated else None
                task_input = TranslationInput.from_document(document, selected_ids=selected, include_existing=True)
                targets = set(selected) if selected is not None else {item.id for item in document.subtitles}
            key = path_key(entry.path)
            docs[key] = _RunDoc(entry, entry.path, targets, replace_existing=(scope == "rows" or mode == "retranslate"))
            inputs[entry.path] = task_input

        total = sum(len(item.targets) for item in docs.values())
        task = self.tasks.create(
            TASK_KIND, uuid.uuid4().hex,
            {"scope": scope, "mode": mode, "documents": sorted(docs_key for docs_key in docs)},
            document_id=entries[0].document_id, run_id=snapshot.run_id, total=total,
        )
        run = _Run(task=task, snapshot=snapshot, scope=scope, mode=mode, docs=docs)
        previous_operations = {item.entry.document_id: item.entry.operation for item in docs.values()}
        for item in docs.values():
            item.entry.run_id = snapshot.run_id
            self._bind_operation(run, item)
        self.tasks.transition(task, "running")
        run.log_tail.append(f"开始翻译 {len(docs)} 个文件，共 {total} 行。")
        try:
            run.runner = self._runner_factory(run.events.put)
            run.runner.start(RunSpec(paths=[item.path for item in docs.values()], inputs=inputs, snapshot=snapshot))
        except Exception as error:
            logger.exception("翻译任务启动失败")
            for item in docs.values():
                item.entry.run_id = None
                item.entry.operation = previous_operations[item.entry.document_id]
            task.error = "start_failed"
            self.tasks.transition(task, "failed")
            raise ProtocolError("start_failed", f"无法启动翻译任务：{_safe_text(error, 200)}", actions=("retry",)) from None
        self._run = run
        self._dirty = True
        # Like the Qt window, the old translations are dropped only once the worker
        # has really started; its frozen input already excludes them.
        for entry in to_clear:
            cleared[entry.document_id] = self.workspace.clear_translations(entry)
        for entry in entries:
            ids = set(changed_source.get(entry.document_id, [])) | set(cleared.get(entry.document_id, []))
            if ids:
                self._queue_rows_event(entry, ids)
        self._checkpoint(run, force=True)
        return {"status": "started", "task": self._payload(run)}

    def _resolve_targets(self, payload: dict, scope: str, mode: str) -> tuple[list[WorkspaceDocument], dict[str, list[int]]]:
        row_ids: dict[str, list[int]] = {}
        if scope == "rows":
            entry = self.workspace.get(payload.get("document_id"))
            raw_ids = payload.get("row_ids")
            if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= MAX_START_ROWS:
                raise ProtocolError("invalid_argument", "请选择要重新翻译的字幕行。")
            ids = list(dict.fromkeys(self.workspace.subtitle_id(entry, item) for item in raw_ids))
            row_ids[entry.document_id] = ids
            return [entry], row_ids
        if scope == "current":
            document_id = payload.get("document_id", self.workspace.active_document_id)
            entry = self.workspace.get(document_id)
            entries = [entry]
        elif scope == "documents":
            raw_ids = payload.get("document_ids")
            if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 200:
                raise ProtocolError("invalid_argument", "请选择要翻译的文件。")
            entries = [self.workspace.get(item) for item in dict.fromkeys(raw_ids)]
        else:
            entries = self.workspace.documents()
        if mode == "continue":
            entries = [item for item in entries if item.document.untranslated_ids()]
            if not entries:
                raise ProtocolError("nothing_to_translate", "没有需要翻译的行；如需重新翻译，请选择“整篇重译”。")
        if not entries:
            raise ProtocolError("nothing_to_translate", "还没有打开字幕文件。", actions=("import",))
        return entries, row_ids

    def _decision_scope(self, prefix: str, entries: list[WorkspaceDocument], extra: str = "") -> str:
        digest = hashlib.sha256(json.dumps([sorted(item.document_id for item in entries), extra]).encode("utf-8")).hexdigest()[:24]
        return f"{prefix}:{digest}"

    def _run_gates(self, payload: dict, scope: str, mode: str, entries: list[WorkspaceDocument],
                   snapshot: Any, values: dict) -> str | dict:
        """Confirmations before a run may change existing translations."""
        if scope == "rows":
            return mode
        if mode == "continue":
            fingerprint = snapshot.semantic_fingerprint
            mismatched = [item.title for item in entries if item.document.translated_count()
                          and not item.document.translation_source_matches(fingerprint)]
            if not mismatched:
                return mode
            policy = values.get("resume_config_change", "ask")
            if policy == "continue":
                return mode
            if policy == "retranslate":
                return self._confirm_retranslate(payload, entries, "retranslate", confirmed=True)
            decision_scope = self._decision_scope("translate_config_change", entries)
            if "decision_id" not in payload:
                decision = self.decisions.create(decision_scope, ("continue", "retranslate", "cancel"), lifetime=300)
                return {"status": "needs_decision", "decision": decision, "kind": "config_changed",
                        "message": "已有译文来自另一套配置：" + "、".join(mismatched[:8]),
                        "files": mismatched[:50]}
            choice = self.decisions.consume(payload["decision_id"], decision_scope)
            if choice == "cancel":
                return {"status": "cancelled"}
            return mode if choice == "continue" else self._confirm_retranslate(payload, entries, "retranslate", confirmed=True)
        return self._confirm_retranslate(payload, entries, "retranslate")

    def _confirm_retranslate(self, payload: dict, entries: list[WorkspaceDocument], mode: str,
                             confirmed: bool = False) -> str | dict:
        replaced = [item.title for item in entries if item.document.translated_count()]
        if not replaced or confirmed:
            return mode
        decision_scope = self._decision_scope("translate_retranslate", entries)
        if "decision_id" not in payload:
            decision = self.decisions.create(decision_scope, ("proceed", "cancel"), lifetime=300)
            return {"status": "needs_decision", "decision": decision, "kind": "retranslate",
                    "message": "整篇重译会清空并替换这些文件的现有译文：" + "、".join(replaced[:8]),
                    "files": replaced[:50]}
        choice = self.decisions.consume(payload["decision_id"], decision_scope)
        return {"status": "cancelled"} if choice == "cancel" else mode

    # ---- live run controls: append (T08), prioritize (T09), pause (T07), checkpoint (T13) ------------
    def _live_run(self) -> _Run:
        run = self._run
        if run is None or run.stop_requested or run.task.state != "running" or run.runner is None:
            raise ProtocolError("task_not_found", "当前没有可调整的运行中翻译任务。")
        return run

    def _run_input(self, run: _Run, entry: WorkspaceDocument, rules: list) -> tuple[TranslationInput, set[int]]:
        """The frozen input of one file for the run's mode (same rules as ``start``)."""
        document = entry.document
        source_changed = document.apply_source_rules(rules)
        if source_changed:
            for sub_id in source_changed:
                entry.row_state(sub_id).revision += 1
            entry.revision += 1
            self._queue_rows_event(entry, set(source_changed))
        if run.mode == "retranslate":
            return (TranslationInput.from_document(document, include_existing=False),
                    {item.id for item in document.subtitles})
        untranslated = document.untranslated_ids()
        selected = untranslated if document.translated_count() and untranslated else None
        task_input = TranslationInput.from_document(document, selected_ids=selected, include_existing=True)
        return task_input, (set(selected) if selected is not None else {item.id for item in document.subtitles})

    def append_documents(self, payload: dict) -> dict:
        """Add files to the RUNNING task (Qt's dynamic append); each gets its own frozen input."""
        raw = payload.get("document_ids")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 200:
            raise ProtocolError("invalid_argument", "请选择要追加到当前翻译任务的文件。")
        run = self._live_run()
        rules = source_rules_for(run.snapshot)
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        for document_id in dict.fromkeys(raw):
            entry = self.workspace.get(document_id)
            key = path_key(entry.path)
            known = run.docs.get(key)
            if known is not None:
                skipped.append({"document_id": document_id,
                                "reason": "paused" if known.paused else "already_in_run"})
                continue
            if entry.document.translated_count() and not entry.document.untranslated_ids() and run.mode != "retranslate":
                skipped.append({"document_id": document_id, "reason": "nothing_to_translate"})
                continue
            task_input, targets = self._run_input(run, entry, rules)
            if run.runner.add_inputs([task_input]) != 1:
                skipped.append({"document_id": document_id, "reason": "queue_closed"})
                continue
            run.docs[key] = _RunDoc(entry, entry.path, targets, replace_existing=(run.mode == "retranslate"))
            entry.run_id = run.snapshot.run_id
            self._bind_operation(run, run.docs[key])
            run.task.total += len(targets)
            run.log_tail.append(f"已追加到当前任务：{entry.title}（{len(targets)} 行）。")
            added.append(document_id)
        if not added and skipped and all(item["reason"] == "queue_closed" for item in skipped):
            raise ProtocolError("append_refused", "本次任务的队列已接近结束，不能再追加；请在任务结束后再开始翻译。")
        if added:
            self._dirty = True
            self._checkpoint(run, force=True)
            self._pending_events.append(self._changed_event(run))
        return {"added": added, "skipped": skipped, "task": self._payload(run)}

    def append_to_running(self, document_id: str) -> dict:
        """Hand-off entry (speech/online -> translation) for a file that arrives while a run is active."""
        return self.append_documents({"document_ids": [document_id]})

    def prioritize(self, payload: dict) -> dict:
        run = self._live_run()
        entry = self.workspace.get(payload.get("document_id"))
        item = run.docs.get(path_key(entry.path))
        if item is None or item.status != "waiting" or run.scope == "rows":
            raise ProtocolError("cannot_prioritize", "只有仍在等待的文件才能调整优先级。")
        task_input, _targets = self._run_input(run, entry, source_rules_for(run.snapshot))
        if not run.runner.prioritize_input(task_input):
            raise ProtocolError("cannot_prioritize", "该文件已被调度，无法再调整优先级。")
        run.log_tail.append(f"已优先翻译：{entry.title}。")
        self._pending_events.append(self._changed_event(run))
        return {"task": self._payload(run)}

    def pause(self, payload: dict) -> dict:
        """Pause chosen files of the running task; the others continue. A paused file is continued by a new start."""
        raw = payload.get("document_ids")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 200:
            raise ProtocolError("invalid_argument", "请选择要暂停的文件。")
        run = self._live_run()
        paths: list[str] = []
        for document_id in dict.fromkeys(raw):
            entry = self.workspace.get(document_id)
            item = run.docs.get(path_key(entry.path))
            if item is not None and item.status in {"waiting", "running"}:
                item.paused = True
                paths.append(item.path)
                run.log_tail.append(f"已请求暂停：{entry.title}。")
        if not paths:
            raise ProtocolError("nothing_to_pause", "所选文件不在运行中的任务里，或已经结束。")
        run.runner.pause_paths(paths)
        self._pending_events.append(self._changed_event(run))
        return {"paused": len(paths), "task": self._payload(run)}

    def _bind_operation(self, run: _Run, item: _RunDoc) -> None:
        previous = item.entry.operation or {}
        generation = previous.get("generation", 0)
        generation = generation if type(generation) is int and generation >= 0 else 0
        item.entry.operation = {
            "operation_id": item.operation_id, "run_id": run.snapshot.run_id,
            "generation": generation + 1, "document_revision": item.entry.revision,
            "scope": run.scope, "mode": run.mode, "target_ids": sorted(item.targets),
            "completed_ids": [], "status": item.status,
            "config_fingerprint": run.snapshot.semantic_fingerprint,
        }

    def _operation_matches(self, run: _Run, item: _RunDoc) -> bool:
        binding = item.entry.operation or {}
        return (binding.get("operation_id") == item.operation_id
                and binding.get("run_id") == run.snapshot.run_id)

    def _refresh_operation(self, run: _Run, item: _RunDoc) -> None:
        if not self._operation_matches(run, item):
            return
        item.entry.operation.update({
            "status": item.status,
            "completed_ids": sorted(item.targets - set(item.entry.document.untranslated_ids())),
            "error": item.error,
        })

    def _checkpoint(self, run: _Run, *, force: bool = False) -> bool:
        """Save the workspace after batches while the run froze 'save progress' on. Returns True when state changed."""
        if not run.snapshot.resume_enabled or self.store is None or not (run.checkpoint_due or force):
            return False
        now = self._clock()
        if not force and now - run.last_checkpoint < CHECKPOINT_INTERVAL_SECONDS:
            return False
        run.last_checkpoint = now
        run.checkpoint_due = False
        previous = run.checkpoint["ok"]
        for item in run.docs.values():
            self._refresh_operation(run, item)
        try:
            self.save()
            run.checkpoint = {"ok": True, "saved": run.checkpoint["saved"] + 1, "message": ""}
        except Exception as error:
            logger.warning("翻译检查点保存失败: %s", type(error).__name__)
            run.checkpoint = {"ok": False, "saved": run.checkpoint["saved"],
                              "message": f"检查点保存失败（{type(error).__name__}），将在下一批重试，也可以手动重试。"}
            run.checkpoint_due = True
            self._failed_checkpoint_run = run
        if run.checkpoint["ok"] and self._failed_checkpoint_run is run:
            self._failed_checkpoint_run = None
        return previous != run.checkpoint["ok"]

    def retry_checkpoint(self, payload: dict | None = None) -> dict:
        run = self._run or self._failed_checkpoint_run
        if run is not None:
            self._checkpoint(run, force=True)
            if run.task.state in TERMINAL_STATES:
                self._finished_payloads[run.task.task_id] = self._payload(run)
            self._pending_events.append(self._changed_event(run))
            return {"checkpoint": dict(run.checkpoint)}
        try:
            self.save()
        except Exception as error:
            raise ProtocolError("checkpoint_failed", f"工作区保存失败（{type(error).__name__}）。", actions=("retry",)) from None
        return {"checkpoint": {"ok": True, "saved": 1, "message": ""}}

    # ---- derived text refresh after terms/typesetting changes (T16) -----------------------------
    def settings_changed(self, keys: set[str]) -> None:
        """Called after a settings save: refresh derived text when a rule/typesetting key changed."""
        relevant = {"preserve_model_linebreaks", "target_visual_chars", "hard_max_visual_chars", "use_glossary",
                    "glossary_mode", "use_proper_nouns", "current_term_preset_id"}
        if keys & relevant:
            self.refresh_derived({})

    def terms_changed(self) -> None:
        self.refresh_derived({})

    def refresh_derived(self, payload: dict | None = None) -> dict:
        """Rebuild processed source text and display translations of idle documents from the current rules.

        Both layers restart from their baselines (source baseline, raw translation), so repeating it never
        stacks replacements. While a run is active the refresh is deferred until it ends (the worker uses
        the rules it froze at start).
        """
        if self._run is not None:
            self._pending_refresh = True
            return {"deferred": True, "changed": []}
        return self._refresh_now()

    def _refresh_now(self) -> dict:
        from core.terms.prompt_policy import GLOSSARY_MODE_PROMPT_ONLY

        self._pending_refresh = False
        glossary, proper_nouns, values = self._current_terms()
        snapshot = build_run_snapshot(values, self._api_config(), glossary, proper_nouns)
        rules = source_rules_for(snapshot)
        use_glossary = bool(values.get("use_glossary", True)) and glossary is not None
        post_rules = (list(getattr(glossary, "rules", []) or [])
                      if use_glossary and snapshot.translate_config.glossary_mode != GLOSSARY_MODE_PROMPT_ONLY else [])
        post = snapshot.post_process
        self.workspace.post_process = post
        changed: list[str] = []
        for entry in self.workspace.documents():
            if entry.run_id is not None:
                continue
            ids = set(entry.document.apply_source_rules(rules)) | set(entry.document.reapply_translation_rules(post_rules, post))
            if ids:
                for sub_id in ids:
                    entry.row_state(sub_id).revision += 1
                entry.revision += 1
                self._queue_rows_event(entry, ids)
                changed.append(entry.document_id)
        if changed:
            self._dirty = True
        return {"deferred": False, "changed": changed}

    # ---- automatic export after a finished file (T10-T12) --------------------------------------
    def _auto_export(self, run: _Run, doc: _RunDoc) -> None:
        snapshot = run.snapshot
        outcome = self.exporter.export_automatic(
            doc.entry, output_dir=snapshot.output_dir, package=snapshot.package_export,
            translate_filename=snapshot.translate_filename)
        record = {"document_id": doc.entry.document_id, "title": doc.entry.title, "ok": bool(outcome.get("ok")),
                  "path": outcome.get("path", ""), "message": outcome.get("message", "")}
        run.exports.append(record)
        if len(run.exports) > 200:
            del run.exports[:50]
        run.log_tail.append(f"已自动导出：{outcome['path']}" if outcome.get("ok") else str(outcome.get("message", "")))
        if outcome.get("ok"):
            self._dirty = True

    # ---- stop -----------------------------------------------------------------------------
    def stop_request(self, payload: dict) -> dict:
        run = self._run
        if run is None:
            raise ProtocolError("task_not_found", "当前没有正在运行的翻译任务。")
        return self.cancel_task(run.task)

    def cancel_task(self, task: Task) -> dict:
        run = self._run
        if run is None or run.task is not task:
            return task.view()
        if task.state not in TERMINAL_STATES and task.state != "cancelling":
            self.tasks.cancel(task.task_id, task.run_id)
            run.stop_requested = True
            run.log_tail.append("正在停止翻译…")
            if run.runner is not None:
                run.runner.request_stop()
            self._pending_events.append(self._changed_event(run))
        return self._payload(run)

    def stop(self) -> bool:
        """Shutdown step: request a stop, report ``True`` once the run is finalized."""
        run = self._run
        if run is None:
            return True
        if not run.stop_requested:
            self.cancel_task(run.task)
        return False

    def close(self, timeout_seconds: float) -> None:
        run = self._run
        if run is None:
            return
        if not run.stop_requested:
            self.cancel_task(run.task)
        if run.runner is not None:
            run.runner.wait(int(max(timeout_seconds, 0.1) * 1000))

    # ---- tick: apply worker results on the host thread ------------------------------------
    def tick(self) -> list[dict[str, Any]]:
        events = self._pending_events
        self._pending_events = []
        events.extend(self._drain_links())
        run = self._run
        if run is None:
            failed = self._failed_checkpoint_run
            if failed is not None and self._checkpoint(failed):
                self._finished_payloads[failed.task.task_id] = self._payload(failed)
                events.append(self._changed_event(failed))
            self._autosave()
            return events
        dirty_rows: dict[str, set[int]] = defaultdict(set)
        progress_changed = False
        for _ in range(EVENTS_PER_TICK):
            try:
                item = run.events.get_nowait()
            except queue.Empty:
                break
            try:
                progress_changed |= self._handle(run, item, dirty_rows)
            except Exception:
                logger.exception("处理翻译结果事件失败")
                run.errors.append({"code": "result_apply_failed", "message": "有一批翻译结果未能写入文档，请查看日志。"})
                progress_changed = True
        for document_id, ids in dirty_rows.items():
            if ids:
                entry = self.workspace.get(document_id)
                events.append(self._rows_event(entry, ids))
                self._dirty = True
        self._guard_lost_thread(run)
        if dirty_rows or progress_changed:
            run.checkpoint_due = True
        if self._checkpoint(run):
            progress_changed = True
        if run.thread_finished:
            events.extend(self._finalize(run))
        elif progress_changed:
            events.append(self._progress_event(run))
        self._autosave()
        return events

    #: Seconds a runner may report "not running" before its missing end signal is assumed lost.
    LOST_THREAD_GRACE_SECONDS = 3.0

    def _guard_lost_thread(self, run: _Run) -> None:
        """Never leave documents locked if a worker thread ended without its finished signal.

        Queued Qt signals can lag the thread end by a few event-loop turns, so the guard waits
        a grace period and only acts while the event queue is empty.
        """
        runner = run.runner
        if run.thread_finished or runner is None or runner.is_running() or not run.events.empty():
            run.idle_since = None
            return
        now = self._clock()
        if run.idle_since is None:
            run.idle_since = now
        elif now - run.idle_since >= self.LOST_THREAD_GRACE_SECONDS:
            logger.error("翻译线程已结束但未收到结束信号，按异常结束处理")
            run.fatal_error = run.fatal_error or "翻译线程异常结束，未返回完成信号。"
            run.errors.append({"code": "worker_lost", "message": run.fatal_error})
            run.thread_finished = True

    def _handle(self, run: _Run, item: tuple, dirty_rows: dict[str, set[int]]) -> bool:
        kind = item[0]
        post = run.snapshot.post_process
        if kind == "log":
            run.log_tail.append(_safe_text(item[1], 300))
            return True
        if kind == "progress":
            event: TranslationProgress = item[1]
            doc = run.docs.get(path_key(event.path))
            if doc is None:
                return False
            if doc.status in {"waiting", "running"}:
                doc.status = "running"
            doc.settled = max(doc.settled, event.settled_count)
            doc.failed = max(doc.failed, event.failed_count)
            return True
        if kind == "file_start":
            doc = run.docs.get(path_key(item[1]))
            if doc is not None and doc.status == "waiting":
                doc.status = "running"
            return True
        if kind == "batch":
            payload = item[1]
            if not (isinstance(payload, tuple) and len(payload) == 2):
                return False
            doc = run.docs.get(path_key(payload[0]))
            if doc is None or not self._operation_matches(run, doc):
                return False
            translations = {int(key): str(value) for key, value in unpack_batch_payload(payload[1]).items()}
            changed = self.workspace.apply_machine_translations(
                doc.entry, translations, post, skip=doc.manual, replace_existing=True)
            if changed:
                doc.entry.document.record_translation_source(run.snapshot.semantic_fingerprint)
                dirty_rows[doc.entry.document_id].update(changed)
            return True
        if kind == "file_done":
            _, path, translations, error, result = item
            doc = run.docs.get(path_key(path))
            if doc is None or not self._operation_matches(run, doc):
                return False
            result = result if isinstance(result, dict) else {}
            stopped = bool(result.get("stopped"))
            converted = {int(key): str(value) for key, value in (translations or {}).items()}
            changed = self.workspace.apply_machine_translations(
                doc.entry, converted, post, skip=doc.manual, replace_existing=bool(result.get("replace_existing")))
            if changed:
                doc.entry.document.record_translation_source(run.snapshot.semantic_fingerprint)
                dirty_rows[doc.entry.document_id].update(changed)
            if doc.entry.document.subtitles and not stopped:
                dirty_rows[doc.entry.document_id].update(self.workspace.fill_missing(doc.entry, doc.manual))
            status = str(result.get("status") or ("error" if error else "success"))
            doc.status = status if status in STATUS_LABELS else "error"
            if doc.paused and doc.status in {"stopped", "waiting", "running"}:
                doc.status = "paused"
            doc.missing = len(result.get("missing_ids") or [])
            if error:
                doc.error = _safe_text(error)
                doc.entry.last_error = doc.error
                run.errors.append({"code": "file_failed", "document_id": doc.entry.document_id,
                                   "title": doc.entry.title, "message": doc.error})
            elif status == "incomplete":
                run.errors.append({"code": "file_incomplete", "document_id": doc.entry.document_id,
                                   "title": doc.entry.title,
                                   "message": f"{doc.missing} 行未能翻译（重试耗尽或校验失败），可再次“继续翻译”。"})
            elif status == "success":
                doc.entry.last_error = ""
                if run.snapshot.auto_export:
                    self._auto_export(run, doc)
            return True
        if kind == "finished":
            run.worker_stopped = bool(item[1])
            return False
        if kind == "error":
            run.fatal_error = _safe_text(item[1])
            run.errors.append({"code": "worker_failed", "message": run.fatal_error})
            return True
        if kind == "thread_finished":
            run.thread_finished = True
            return False
        return False

    # ---- finalize -------------------------------------------------------------------------
    def _finalize(self, run: _Run) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        task = run.task
        for item in run.docs.values():
            item.entry.run_id = None
            if item.status in {"waiting", "running"}:
                item.status = ("paused" if item.paused else
                               "stopped" if (run.stop_requested or run.worker_stopped) else "error")
        statuses = [item.status for item in run.docs.values()]
        stopped = run.stop_requested or run.worker_stopped or "stopped" in statuses
        if stopped and task.state == "running":
            self.tasks.cancel(task.task_id, task.run_id)
        task.completed = sum(item.settled for item in run.docs.values())
        if task.state == "cancelling":
            self.tasks.transition(task, "cancelled")
        elif run.fatal_error or (statuses and all(status == "error" for status in statuses)):
            task.error = "worker_failed" if run.fatal_error else "all_files_failed"
            self.tasks.transition(task, "failed")
        else:
            if not any(item.missing for item in run.docs.values()):
                task.completed = task.total
            self.tasks.transition(task, "completed")
        self._run = None
        self._dirty = True
        if run.snapshot.resume_enabled and self.store is not None:
            self._checkpoint(run, force=True)
        if self._pending_refresh:
            self._refresh_now()
        events.append({"event": "tasks.log", "task_id": task.task_id, "run_id": task.run_id,
                       "payload": {"lines": list(run.log_tail), "state": "running"}, "critical": False})
        payload = self._payload(run)
        self._finished_payloads[task.task_id] = payload
        while len(self._finished_payloads) > 20:
            self._finished_payloads.pop(next(iter(self._finished_payloads)))
        events.append({"event": "tasks.changed", "task_id": task.task_id, "run_id": task.run_id, "payload": payload})
        return events

    # ---- views / events -------------------------------------------------------------------
    def describe_task(self, task: Task) -> dict:
        run = self._run
        if run is not None and run.task is task:
            return self._payload(run)
        return self._finished_payloads.get(task.task_id, task.view())

    def _payload(self, run: _Run) -> dict[str, Any]:
        task = run.task
        if task.state not in TERMINAL_STATES:
            task.completed = min(task.total, sum(item.settled for item in run.docs.values()))
        view = task.view()
        view.update({
            "scope": run.scope,
            "mode": run.mode,
            "stop_requested": run.stop_requested,
            "files": [{
                "document_id": item.entry.document_id, "title": item.entry.title, "status": item.status,
                "status_label": STATUS_LABELS.get(item.status, item.status),
                "target": len(item.targets), "settled": item.settled, "failed": item.failed,
                "missing": item.missing, "error": item.error, "paused": item.paused,
                "operation_id": item.operation_id,
            } for item in run.docs.values()],
            "errors": run.errors[-20:],
            "log": list(run.log_tail)[-30:],
            "checkpoint": {"enabled": bool(run.snapshot.resume_enabled), **run.checkpoint},
            "exports": run.exports[-20:],
            "auto_export": bool(run.snapshot.auto_export),
        })
        return view

    def _changed_event(self, run: _Run) -> dict[str, Any]:
        return {"event": "tasks.changed", "task_id": run.task.task_id, "run_id": run.task.run_id,
                "payload": self._payload(run)}

    def _progress_event(self, run: _Run) -> dict[str, Any]:
        return {"event": "tasks.progress", "task_id": run.task.task_id, "run_id": run.task.run_id,
                "payload": self._payload(run), "critical": False}

    def _rows_event(self, entry: WorkspaceDocument, subtitle_ids: set[int]) -> dict[str, Any]:
        ordered = sorted(subtitle_ids)
        payload: dict[str, Any] = {"document_id": entry.document_id, "revision": entry.revision,
                                   "summary": entry.summary()}
        if len(ordered) > MAX_REPORTED_ROW_IDS:
            payload["all"] = True
            payload["row_ids"] = []
        else:
            payload["all"] = False
            payload["row_ids"] = [self.workspace.row_id(entry, item) for item in ordered]
        return {"event": "documents.rows_changed", "document_id": entry.document_id,
                "revision": entry.revision, "payload": payload}

    def _queue_rows_event(self, entry: WorkspaceDocument, ids: set[int]) -> None:
        self._pending_events.append(self._rows_event(entry, ids))
