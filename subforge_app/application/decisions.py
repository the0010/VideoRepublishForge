"""Scoped, expiring, one-use user decisions."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Callable
from uuid import uuid4

from subforge_app.frontend_bridge.protocol import ProtocolError


@dataclass(frozen=True)
class Decision:
    decision_id: str
    scope: str
    options: tuple[str, ...]
    expires_at: float


class DecisionRegistry:
    def __init__(self, *, clock: Callable[[], float] = monotonic, capacity: int = 128) -> None:
        self._clock = clock
        self._capacity = capacity
        self._pending: dict[str, Decision] = {}
        #: Answered decisions waiting for the operation that asked for them.
        #: One use only: ``consume`` removes the entry, so an answer can never
        #: authorise a second operation or a different scope.
        self._granted: dict[str, tuple[str, str, float]] = {}

    def create(self, scope: str, options: tuple[str, ...], *, lifetime: float = 60) -> dict:
        self._pending = {key: value for key, value in self._pending.items() if value.expires_at > self._clock()}
        if not scope or not options or len(set(options)) != len(options) or lifetime <= 0:
            raise ValueError("decision requires scope, distinct options and positive lifetime")
        if len(self._pending) >= self._capacity:
            raise ProtocolError("decision_capacity", "待处理确认过多，请先处理当前确认。")
        decision = Decision(uuid4().hex, scope, options, self._clock() + lifetime)
        self._pending[decision.decision_id] = decision
        return {"decision_id": decision.decision_id, "scope": scope, "options": list(options), "expires_in_ms": int(lifetime * 1000)}

    def respond(self, payload: dict) -> dict:
        decision_id = payload.get("decision_id")
        if not isinstance(decision_id, str):
            raise ProtocolError("invalid_argument", "确认身份无效。")
        decision = self._pending.get(decision_id)
        if decision is None or decision.expires_at <= self._clock():
            self._pending.pop(decision_id, None)
            raise ProtocolError("decision_expired", "该确认已过期，请重新发起操作。")
        if payload.get("scope") != decision.scope:
            raise ProtocolError("decision_scope_mismatch", "该确认与当前操作对象不匹配。")
        option = payload.get("option")
        if option not in decision.options:
            raise ProtocolError("invalid_decision", "请选择当前确认提供的选项。")
        self._pending.pop(decision_id)
        now = self._clock()
        self._granted = {key: value for key, value in self._granted.items() if value[2] > now}
        if len(self._granted) >= self._capacity:
            self._granted.pop(next(iter(self._granted)))
        self._granted[decision_id] = (decision.scope, option, now + 300)
        return {"decision_id": decision_id, "scope": decision.scope, "option": option, "accepted": True}

    def consume(self, decision_id: object, scope: str) -> str:
        """Return the option the user chose for ``scope``, exactly once.

        Raises ``decision_required`` for unknown, expired, already used or
        differently scoped answers, so callers fail closed.
        """
        entry = self._granted.get(decision_id) if isinstance(decision_id, str) else None
        if entry is None or entry[0] != scope or entry[2] <= self._clock():
            raise ProtocolError("decision_required", "需要先确认该操作；请重新发起并在确认窗口中选择。")
        del self._granted[decision_id]
        return entry[1]

