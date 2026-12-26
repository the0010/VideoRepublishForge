"""Explicit, idempotent shutdown; failed saves require a deliberate choice."""

from __future__ import annotations

from typing import Callable

from subforge_app.frontend_bridge.protocol import ProtocolError


class ShutdownCoordinator:
    def __init__(self, *, stop: Callable[[], bool], save: Callable[[], None]) -> None:
        self._stop = stop
        self._save = save
        self.phase = "running"
        self.explicit_discard = False

    def view(self) -> dict:
        return {
            "phase": self.phase,
            "can_exit": self.phase == "ready",
            "accepts_tasks": self.phase == "running",
            "save_failed": self.phase == "save_failed",
            "explicit_discard": self.explicit_discard,
            "actions": ["retry", "return", "explicit_exit"] if self.phase == "save_failed" else (["return"] if self.phase == "stopping" else []),
        }

    def request(self, payload: dict | None = None) -> dict:
        if self.phase in {"ready", "save_failed"}:
            return self.view()
        self.phase = "stopping"
        return self.poll()

    def poll(self) -> dict:
        if self.phase != "stopping":
            return self.view()
        try:
            if not self._stop():
                return self.view()
            self.phase = "saving"
            self._save()
        except Exception:
            self.phase = "save_failed"
            return self.view()
        self.phase = "ready"
        return self.view()

    def action(self, payload: dict) -> dict:
        action = payload.get("action")
        if action == "return" and self.phase in {"stopping", "save_failed"}:
            self.phase = "running"
        elif action == "retry" and self.phase == "save_failed":
            self.phase = "stopping"
            return self.poll()
        elif action == "explicit_exit" and self.phase == "save_failed":
            self.explicit_discard = True
            self.phase = "ready"
        else:
            raise ProtocolError("invalid_close_action", "当前关闭阶段不支持该选择。")
        return self.view()
