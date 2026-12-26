"""Window state persistence and UI-thread diagnostics for the WinUI front end.

* ``window.get_state`` / ``window.save_state`` keep the window position, client size and maximized flag
  in a private JSON file (``WINUI_WINDOW_STATE_PATH``). The Qt front end keeps its own values in QSettings;
  the two are never mixed because their frame coordinates mean different things (W06).
* ``diagnostics.ui_stall`` receives the front end's own heartbeat watchdog reports (W07): the WinUI process
  measures its UI-thread responsiveness and reports stalls; the host writes one bounded, credential-free
  log line per report and keeps the latest few for the settings page. Nothing here reads user files.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from subforge_app.frontend_bridge.protocol import ProtocolError

from .routing import DomainRegistration

logger = logging.getLogger(__name__)

MIN_CLIENT = 320
MAX_CLIENT = 20000
MAX_COORDINATE = 100000
STALL_HISTORY = 20
_PAGE_NAME_LIMIT = 64


def _integer(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ProtocolError("invalid_argument", f"窗口参数 {name} 必须是 {low} 到 {high} 的整数。")
    return value


class WindowDomain:
    def __init__(self, *, path: str | Path | None = None, clock=time.time) -> None:
        if path is None:
            from subforge_app.local_data_paths import WINUI_WINDOW_STATE_PATH

            path = WINUI_WINDOW_STATE_PATH
        self.path = Path(path)
        self._clock = clock
        self._stalls: deque[dict[str, Any]] = deque(maxlen=STALL_HISTORY)

    def registration(self) -> DomainRegistration:
        return DomainRegistration(
            name="window", prefixes=("window.", "diagnostics."),
            methods={"window.get_state": self.get_state, "window.save_state": self.save_state,
                     "diagnostics.ui_stall": self.report_stall, "diagnostics.state": self.diagnostics_state},
            side_effect_methods=frozenset({"window.save_state", "diagnostics.ui_stall"}),
        )

    # ---- window state ---------------------------------------------------------------------
    def _load(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return None
        try:
            return {
                "x": _integer(raw.get("x"), "x", -MAX_COORDINATE, MAX_COORDINATE),
                "y": _integer(raw.get("y"), "y", -MAX_COORDINATE, MAX_COORDINATE),
                "width": _integer(raw.get("width"), "width", MIN_CLIENT, MAX_CLIENT),
                "height": _integer(raw.get("height"), "height", MIN_CLIENT, MAX_CLIENT),
                "maximized": raw.get("maximized") is True,
            }
        except ProtocolError:
            return None

    def get_state(self, payload: dict | None = None) -> dict[str, Any]:
        return {"state": self._load()}

    def save_state(self, payload: dict) -> dict[str, Any]:
        state = {
            "x": _integer(payload.get("x"), "x", -MAX_COORDINATE, MAX_COORDINATE),
            "y": _integer(payload.get("y"), "y", -MAX_COORDINATE, MAX_COORDINATE),
            "width": _integer(payload.get("width"), "width", MIN_CLIENT, MAX_CLIENT),
            "height": _integer(payload.get("height"), "height", MIN_CLIENT, MAX_CLIENT),
            "maximized": payload.get("maximized") is True,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump({"version": 1, **state}, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError:
            raise ProtocolError("window_state_save_failed", "窗口位置未能保存。") from None
        finally:
            temporary.unlink(missing_ok=True)
        return {"state": state}

    # ---- diagnostics ----------------------------------------------------------------------
    def report_stall(self, payload: dict) -> dict[str, Any]:
        duration = payload.get("duration_ms")
        if type(duration) is not int or not 100 <= duration <= 3_600_000:
            raise ProtocolError("invalid_argument", "卡顿时长无效。")
        page = payload.get("page", "")
        page = page.strip()[:_PAGE_NAME_LIMIT] if isinstance(page, str) else ""
        recovered = payload.get("recovered") is True
        entry = {"at": int(self._clock()), "duration_ms": duration, "page": page, "recovered": recovered}
        self._stalls.append(entry)
        # One bounded line, no user content: page identifier and duration only.
        logger.warning("WinUI 界面线程卡顿 %d ms（页面=%s，已恢复=%s）", duration, page or "未知", recovered)
        return {"recorded": True}

    def diagnostics_state(self, payload: dict | None = None) -> dict[str, Any]:
        return {"stalls": list(self._stalls)}
