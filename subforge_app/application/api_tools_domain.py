"""API connectivity check and model-list fetching for the WinUI settings page.

The logic is the Qt form's (``gui/api_connection_check.py`` / ``FetchModelsWorker``): the check only lists
the models (inference is not verified) and every upstream message is redacted, with the real keys passed
as extra secrets, before it is shortened and shown. Runs in one worker thread at a time; the result is put
in a queue and published by :meth:`tick` as an ``api.tools_changed`` event with a complete snapshot.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from typing import Any

from core.redaction import redact_text
from subforge_app.frontend_bridge.protocol import ProtocolError

from .routing import DomainRegistration

logger = logging.getLogger(__name__)


class ApiToolsDomain:
    def __init__(self, *, api_config: Callable[[], Any], checker: Callable[[Any], Any] | None = None,
                 model_lister: Callable[[Any], list[str]] | None = None) -> None:
        self._api_config = api_config
        self._checker = checker
        self._lister = model_lister
        self._events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._checking = False
        self._fetching = ""
        self._results: list[dict[str, Any]] = []
        self._models: dict[str, list[str]] = {}
        #: side -> model -> {"supported": [...], "default": str}; only Codex advertises these (A05).
        self._efforts: dict[str, dict[str, dict[str, Any]]] = {}
        self._model_errors: dict[str, str] = {}
        self._dirty = False

    def registration(self) -> DomainRegistration:
        methods = {"api.tools_state": self.state, "api.check": self.check, "api.fetch_models": self.fetch_models}
        return DomainRegistration(
            name="api_tools", prefixes=("api.",), methods=methods,
            side_effect_methods=frozenset({"api.check", "api.fetch_models"}),
            tick=self.tick, stop=self.stop, close=lambda timeout: self.stop(),
        )

    def state(self, payload: dict | None = None) -> dict[str, Any]:
        return {"checking": self._checking, "fetching": self._fetching, "results": list(self._results),
                "models": {side: list(items) for side, items in self._models.items()},
                "efforts": {side: dict(items) for side, items in self._efforts.items()},
                "model_errors": dict(self._model_errors)}

    def _idle(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise ProtocolError("task_running", "已有一个 API 检查正在进行，请稍候。")

    @staticmethod
    def _secrets(config: Any) -> tuple[str, ...]:
        return tuple(v for v in (getattr(config, "api_key", ""), getattr(config, "backup_api_key", "")) if v)

    def _safe(self, error: BaseException, config: Any) -> str:
        message = redact_text(str(error), extra_secrets=self._secrets(config))
        return message[:120]

    def check(self, payload: dict | None = None) -> dict[str, Any]:
        self._idle()
        config = self._api_config()
        endpoints = [("主 API", config)]
        results: list[dict[str, Any]] = []
        if config.backup_enabled:
            from core.llm.types import build_backup_config, has_backup_configuration

            if has_backup_configuration(config):
                endpoints.append(("备用 API", build_backup_config(config)))
            else:
                results.append({"label": "备用 API", "ok": False, "detail": "配置不完整"})
        if not config.is_ready() and len(endpoints) == 1 and not results:
            results.append({"label": "主 API", "ok": False, "detail": "请先填写接口地址和模型"})
            self._results = results
            self._dirty = True
            return self.state()
        self._checking = True
        self._results = []

        def work() -> None:
            checker = self._checker
            if checker is None:
                from core.llm.client import check_api_connection as checker
            for label, candidate in endpoints:
                if not candidate.is_ready():
                    results.append({"label": label, "ok": False, "detail": "请先填写接口地址和模型"})
                    continue
                try:
                    checker(candidate)
                    from core.llm.types import PROVIDER_CODEX_LOCAL

                    detail = "本机配置已读取（接口与推理未验证）" if candidate.provider == PROVIDER_CODEX_LOCAL else "模型列表可访问（推理未验证）"
                    results.append({"label": label, "ok": True, "detail": detail})
                except Exception as error:
                    results.append({"label": label, "ok": False, "detail": self._safe(error, config)})
            self._events.put(("checked", results))

        self._thread = threading.Thread(target=work, name="api-check", daemon=True)
        self._thread.start()
        self._dirty = True
        return self.state()

    def auto_check(self) -> bool:
        """The automatic check (start-up, saved API changes): silent when it is not applicable."""
        config = self._api_config()
        if not getattr(config, "auto_check_connection", True) or not config.is_ready():
            return False
        if self._thread is not None and self._thread.is_alive():
            return False
        try:
            self.check()
        except ProtocolError:
            return False
        return True

    def fetch_models(self, payload: dict) -> dict[str, Any]:
        self._idle()
        side = payload.get("side", "main")
        if side not in {"main", "backup"}:
            raise ProtocolError("invalid_argument", "请选择主 API 或备用 API。")
        config = self._api_config()
        target = config
        if side == "backup":
            from core.llm.types import build_backup_config, has_backup_configuration

            if not has_backup_configuration(config):
                raise ProtocolError("api_not_configured", "备用 API 配置不完整。")
            target = build_backup_config(config)
        if not target.is_ready():
            raise ProtocolError("api_not_configured", "请先填写接口地址和模型。")
        self._fetching = side
        self._model_errors.pop(side, None)

        def work() -> None:
            client = None
            try:
                lister = self._lister
                entries: list[Any]
                if lister is not None:
                    entries = list(lister(target))
                else:
                    from core.llm.client import LLMClient

                    client = LLMClient(target)
                    catalog = getattr(client, "list_model_catalog", None)
                    entries = list(catalog(timeout=10)) if callable(catalog) else list(client.list_models(timeout=10))
                ids: list[str] = []
                efforts: dict[str, dict[str, Any]] = {}
                for entry in entries[:2000]:
                    model = entry if isinstance(entry, str) else str(getattr(entry, "model", ""))
                    if not model:
                        continue
                    ids.append(model)
                    supported = [str(v) for v in getattr(entry, "supported_efforts", ()) or ()][:12]
                    if supported:
                        efforts[model] = {"supported": supported, "default": str(getattr(entry, "default_effort", "") or "")}
                self._events.put(("models", side, ids, None, efforts))
            except Exception as error:
                self._events.put(("models", side, None, self._safe(error, config), {}))
            finally:
                close = getattr(client, "close", None)
                if callable(close):
                    close()

        self._thread = threading.Thread(target=work, name="api-models", daemon=True)
        self._thread.start()
        self._dirty = True
        return self.state()

    def tick(self) -> list[dict[str, Any]]:
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            self._dirty = True
            if event[0] == "checked":
                self._checking = False
                self._results = event[1]
            else:
                _tag, side, ids, error, efforts = event
                self._fetching = ""
                if error is not None:
                    self._model_errors[side] = error
                else:
                    self._models[side] = sorted(set(ids))
                    self._efforts[side] = efforts
        if self._dirty:
            self._dirty = False
            return [{"event": "api.tools_changed", "critical": True, "payload": self.state()}]
        return []

    def stop(self) -> bool:
        return self._thread is None or not self._thread.is_alive()
