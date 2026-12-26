"""Synthetic application composition used by the opt-in WinUI bridge host."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from subforge_app.frontend_bridge.protocol import ProtocolError

from .decisions import DecisionRegistry
from .documents import SyntheticDocumentService, integer
from .settings import SettingsService, SettingsStore
from .shutdown import ShutdownCoordinator
from .tasks import TERMINAL_STATES, TaskRegistry


class SyntheticApplicationService:
    """No files, credentials, components, executors, models or network access.

    Call all methods on the owning host thread. ``tick`` deliberately performs
    a bounded amount of deterministic synthetic work and returns event intents;
    only the bridge assigns outgoing stream sequences.
    """

    side_effect_methods = frozenset({
        "documents.synthetic", "documents.import_text", "documents.edit", "documents.batch", "documents.undo", "documents.redo",
        "settings.update", "translation.simulate", "tasks.advance", "tasks.cancel",
        "decisions.respond", "app.request_close", "app.close_action",
    })

    def __init__(self, *, settings_store: SettingsStore | None = None) -> None:
        self.documents = SyntheticDocumentService()
        self.documents.synthetic({"count": 1000})
        self.settings = SettingsService(settings_store)
        self.tasks = TaskRegistry()
        self.decisions = DecisionRegistry()
        self.shutdown = ShutdownCoordinator(stop=self._stop_tasks, save=self._save)
        self._handlers = {
            "app.bootstrap": self.bootstrap,
            "app.activate": lambda payload: {"activated": True, "synthetic": True},
            "app.request_close": self.shutdown.request,
            "app.close_action": self.shutdown.action,
            "settings.get": self.settings.get,
            "settings.update": self.settings.update,
            "documents.synthetic": self._replace_document,
            "documents.import_text": self._import_text,
            "documents.export_text": self.documents.export_text,
            "documents.list": self.documents.list_documents,
            "documents.rows": self.documents.rows,
            "documents.edit": self.documents.edit,
            "documents.batch": self.documents.batch,
            "documents.undo": self.documents.undo,
            "documents.redo": self.documents.redo,
            "translation.simulate": self._simulate,
            "tasks.get": self._get_tasks,
            "tasks.advance": self._advance,
            "tasks.cancel": self._cancel,
            "decisions.respond": self.decisions.respond,
        }
        self.methods = {
            method: (lambda payload, method=method: self.dispatch(method, payload))
            for method in self._handlers
        }

    def dispatch(self, method: str, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ProtocolError("invalid_argument", "命令参数必须是对象。")
        handler = self._handlers.get(method) if isinstance(method, str) else None
        if handler is None:
            raise ProtocolError("method_not_found", "宿主不支持该命令。")
        if self.shutdown.phase != "running" and method in self.side_effect_methods and method not in {"app.request_close", "app.close_action", "tasks.cancel"}:
            raise ProtocolError("app_closing", "程序正在关闭，请等待或返回程序。")
        return handler(payload)

    def bootstrap(self, payload: dict) -> dict:
        return {
            "synthetic": True,
            "capabilities": sorted(self.methods),
            **self.documents.list_documents({}),
            "settings": self.settings.get({}),
            "tasks": self.tasks.views(),
            "shutdown": self.shutdown.view(),
        }

    def _replace_document(self, payload: dict) -> dict:
        if self.tasks.active():
            raise ProtocolError("task_running", "请先取消当前合成任务，再更换字幕。")
        return self.documents.synthetic(payload)

    def _import_text(self, payload: dict) -> dict:
        if self.tasks.active():
            raise ProtocolError("task_running", "请先取消当前合成任务，再更换字幕。")
        return self.documents.import_text(payload)

    def disconnect(self) -> None:
        """Stop synthetic work immediately after EOF or a protocol failure."""
        self.shutdown.request()

    def _simulate(self, payload: dict) -> dict:
        if not self.shutdown.view()["accepts_tasks"]:
            raise ProtocolError("app_closing", "程序正在关闭，不能启动新任务。")
        if self.tasks.active():
            raise ProtocolError("task_running", "请先等待或取消当前合成任务。")
        document = self.documents._get(payload)
        self.documents._expected(document, payload)
        operation_id = payload.get("operation_id", uuid4().hex)
        run_id = uuid4().hex
        frozen = {
            "revision": document.revision,
            "rows": [(row_id, document.rows[row_id].revision) for row_id in document.order],
            "settings": self.settings.get({})["settings"],
        }
        # Register before mutating document run ownership, so capacity errors
        # cannot replace a valid run with an unregistered identity.
        task = self.tasks.create("synthetic_translation", operation_id, frozen, document_id=document.document_id, run_id=run_id, total=len(document.order))
        document.run_id = task.run_id
        self.tasks.transition(task, "running")
        if task.total == 0:
            self.tasks.transition(task, "completed")
        return task.view()

    def _get_tasks(self, payload: dict) -> dict:
        if "task_id" in payload:
            return self.tasks.get(payload.get("task_id"), payload.get("run_id")).view()
        return {"tasks": self.tasks.views()}

    def _cancel(self, payload: dict) -> dict:
        return self.tasks.cancel(payload.get("task_id"), payload.get("run_id")).view()

    def _advance(self, payload: dict) -> dict:
        task = self.tasks.get(payload.get("task_id"), payload.get("run_id"))
        limit = integer(payload.get("limit", 20), "limit", minimum=1, maximum=200)
        if task.state in TERMINAL_STATES:
            return task.view()
        if task.state == "cancelling":
            self.tasks.transition(task, "cancelled")
            return task.view()
        if task.state != "running":
            raise ProtocolError("invalid_task_transition", "该任务当前无法推进。")
        try:
            for _ in range(min(limit, task.total - task.completed)):
                row_id, row_revision = task.frozen["rows"][task.completed]
                self.documents.apply_machine_result({
                    "document_id": task.document_id,
                    "run_id": task.run_id,
                    "row_id": row_id,
                    "expected_revision": task.frozen["revision"],
                    "expected_row_revision": row_revision,
                    "translation": f"（合成译文）第 {task.completed + 1} 行。",
                })
                task.frozen["revision"] += 1
                task.completed += 1
            if task.completed == task.total:
                self.tasks.transition(task, "completed")
        except ProtocolError as exc:
            task.error = exc.code
            self.tasks.transition(task, "failed")
        return task.view()

    def tick(self, limit: int = 20) -> list[dict[str, Any]]:
        integer(limit, "limit", minimum=1, maximum=200)
        events = []
        for task in self.tasks.active():
            prior_completed = task.completed
            state = self._advance({"task_id": task.task_id, "run_id": task.run_id, "limit": limit})
            events.append({"event": "tasks.changed", "task_id": task.task_id, "run_id": task.run_id, "payload": state})
            if task.completed != prior_completed:
                document = self.documents._get({"document_id": task.document_id})
                events.append({"event": "documents.changed", "document_id": task.document_id, "revision": document.revision, "payload": document.summary()})
        previous_phase = self.shutdown.phase
        shutdown = self.shutdown.poll()
        if shutdown["phase"] != previous_phase:
            events.append({"event": "app.shutdown", "payload": shutdown})
        return events

    def _stop_tasks(self) -> bool:
        for task in self.tasks.active():
            self.tasks.cancel(task.task_id, task.run_id)
            self.tasks.transition(task, "cancelled")
        return True

    @staticmethod
    def _save() -> None:
        # Synthetic state has no durability promise. No real store is touched.
        return None
