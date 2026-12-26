"""Bounded task identities and explicit cancellation/terminal transitions."""

from __future__ import annotations

import copy
import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from subforge_app.frontend_bridge.protocol import ProtocolError


TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
TRANSITIONS = {
    "pending": {"running", "cancelling", "failed"},
    "running": {"cancelling", "completed", "failed"},
    "cancelling": {"cancelled", "failed"},
}


@dataclass
class Task:
    task_id: str
    run_id: str
    operation_id: str
    kind: str
    document_id: str | None = None
    state: str = "pending"
    completed: int = 0
    total: int = 0
    error: str | None = None
    frozen: dict[str, Any] = field(default_factory=dict, repr=False)

    def view(self) -> dict:
        return {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "kind": self.kind,
            "document_id": self.document_id,
            "state": self.state,
            "completed": self.completed,
            "total": self.total,
            "can_cancel": self.state in {"pending", "running"},
            "can_pause": False,
            "terminal": self.state in TERMINAL_STATES,
            "error": self.error,
        }


class TaskRegistry:
    def __init__(self, capacity: int = 256) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self._tasks: OrderedDict[str, Task] = OrderedDict()
        # Retain logical identities even after their terminal display task is
        # retired; once the bounded session budget is exhausted, reject new
        # operations instead of making an old identity executable again.
        self._operations: dict[str, tuple[str, str]] = {}

    def create(self, kind: str, operation_id: str, frozen: dict, *, document_id: str | None = None, run_id: str | None = None, total: int = 0) -> Task:
        if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128:
            raise ProtocolError("invalid_argument", "任务操作身份无效。")
        fingerprint = hashlib.sha256(json.dumps({"kind": kind, "frozen": frozen, "document_id": document_id}, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        existing = self._operations.get(operation_id)
        if existing is not None:
            expected, task_id = existing
            if expected != fingerprint:
                raise ProtocolError("operation_conflict", "相同操作身份不能用于不同参数。")
            if task_id not in self._tasks:
                raise ProtocolError("operation_retired", "该操作已结束并退出任务列表，请勿重放。")
            return self._tasks[task_id]
        if len(self._operations) >= self.capacity:
            raise ProtocolError("task_capacity", "本次合成会话已达到任务数量上限，请结束并重新启动。")
        task = Task(uuid4().hex, run_id or uuid4().hex, operation_id, kind, document_id, total=total, frozen=copy.deepcopy(frozen))
        self._tasks[task.task_id] = task
        self._operations[operation_id] = (fingerprint, task.task_id)
        return task

    def get(self, task_id: Any, run_id: Any = None) -> Task:
        if not isinstance(task_id, str) or task_id not in self._tasks:
            raise ProtocolError("task_not_found", "该任务已不存在。")
        task = self._tasks[task_id]
        if run_id is not None and run_id != task.run_id:
            raise ProtocolError("stale_run", "该任务运行批次已失效。")
        return task

    @staticmethod
    def transition(task: Task, state: str) -> Task:
        if state == task.state:
            return task
        if state not in TRANSITIONS.get(task.state, set()):
            raise ProtocolError("invalid_task_transition", "任务状态已变化，不能执行该操作。")
        task.state = state
        if state in TERMINAL_STATES:
            task.frozen.clear()
        return task

    def cancel(self, task_id: Any, run_id: Any = None) -> Task:
        task = self.get(task_id, run_id)
        if task.state in TERMINAL_STATES or task.state == "cancelling":
            return task
        return self.transition(task, "cancelling")

    def active(self) -> list[Task]:
        return [task for task in self._tasks.values() if task.state not in TERMINAL_STATES]

    def all(self) -> list[Task]:
        return list(self._tasks.values())

    def views(self) -> list[dict]:
        return [task.view() for task in self._tasks.values()]

