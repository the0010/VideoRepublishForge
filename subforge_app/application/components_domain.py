"""Component management domain of the WinUI host.

Reuses the product's own pieces: ``ComponentResolver`` (local inventory: file list and sizes only, never
payload hashes), ``ComponentService`` (official-source check, download, verified atomic install) and the
Qt-free ``ComponentUpdatePresenter`` that decides which action a component offers. Nothing here knows a
URL: the bundled fallback manifest is only used after the user agreed for *that one operation*.

Rules:

* the fallback source needs a one-use decision per operation (``components:fallback:<operation_id>``); the
  answer is never cached, so the next failure asks again;
* worker threads only put snapshots in a queue; presenters change in :meth:`tick`;
* a stale operation (its component was re-checked meanwhile) is cancelled instead of applied;
* ``stop()`` cancels running operations and returns ``True`` only when every thread has ended (an install
  inside its atomic commit cannot be cancelled, so shutdown waits for it).

Also here (C01-C07): the global FFmpeg override (``component_overrides``), "check all" and the scheduled
automatic check (official source only, never installs, never asks for the fallback), the official version
history, the OpenCode CLI card, the read-only official links and the full detail view of a component.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.redaction import redact_text
from subforge_app.frontend_bridge.protocol import ProtocolError

from .routing import DomainRegistration

logger = logging.getLogger(__name__)

EMIT_INTERVAL_SECONDS = 0.4
GROUP_TITLES = {
    "tools": "外部工具", "whisper": "Whisper 资源", "whisper_models": "Whisper 模型",
    "speech_models": "Qwen 语音模型", "speech_runtime": "语音模型运行时", "hunspell": "拼写检查词典",
}
INSTALL_ACTIONS = {"install", "update", "repair", "install_managed_copy"}
BATCH_CONCURRENCY = 3
AUTO_CHECK_RETRY_SECONDS = 30 * 60  # same as the Qt page
AUTO_CHECK_EVALUATE_SECONDS = 60.0
DETAIL_ERROR_LIMIT = 8000
BUSY_PHASES = frozenset({"querying_upstream", "querying_fallback", "downloading", "verifying", "installing",
                         "cancelling", "upstream_failed_awaiting_consent"})
#: Groups with many near-identical entries: the page shows one searchable selector and a single card (Qt does the same).
SELECTOR_GROUPS = frozenset({"whisper_models", "hunspell"})
KIND_TEXT = {"executable": "可执行工具", "bundle": "运行组件包", "model": "模型", "dictionary": "词典"}
PHASE_TEXT = {
    "idle": "等待操作", "querying_upstream": "检查官方来源", "upstream_failed_awaiting_consent": "等待兜底来源选择",
    "querying_fallback": "检查兜底来源", "ready": "候选已就绪", "downloading": "下载中", "verifying": "校验中",
    "installing": "安装中", "complete": "完成", "cancelling": "取消中", "cancelled": "已取消", "failed": "失败",
}


def component_group_problems() -> dict[str, str]:
    """Why a group has no entries although it normally has some (a catalog or resource lock that cannot be read).

    The page shows the reason instead of silently dropping the group, like the Qt page's "清单不可用" card. Only a short
    reason without paths is returned.
    """
    problems: dict[str, str] = {}
    try:
        from subforge_app.components.speech_models import SPEECH_MODEL_ENTRIES  # noqa: F401
    except Exception as error:
        problems["speech_models"] = f"语音模型清单不可用（{type(error).__name__}）。请修复资源锁文件后重启程序。"
    try:
        from subforge_app.components.runtime_catalog import RUNTIME_CATALOG_ERROR

        if RUNTIME_CATALOG_ERROR is not None:
            problems["speech_runtime"] = "语音模型运行时清单不可用。请修复资源锁文件后重启程序。"
    except Exception as error:
        problems["speech_runtime"] = f"语音模型运行时清单不可用（{type(error).__name__}）。请修复资源锁文件后重启程序。"
    return problems


def component_groups() -> dict[str, list[str]]:
    """Component ids per group, in page order (same grouping as the Qt page)."""
    from subforge_app.components.hunspell_catalog import INSTALLABLE_HUNSPELL_ENTRIES
    from subforge_app.components.whisper_models import SUPPORTED_WHISPER_MODELS

    groups: dict[str, list[str]] = {
        "tools": ["yt-dlp", "ffmpeg", "deno", "pot-provider"],
        "whisper": ["whisper-cpu", "whisper-cuda", "whisper-vad:silero"],
        "whisper_models": [entry.component_id for entry in SUPPORTED_WHISPER_MODELS],
        "speech_models": [], "speech_runtime": [], "hunspell": [],
    }
    try:
        from subforge_app.components.speech_models import SPEECH_MODEL_ENTRIES

        groups["speech_models"] = [entry.component_id for entry in SPEECH_MODEL_ENTRIES]
    except Exception:
        pass
    try:
        from subforge_app.components.runtime_catalog import RUNTIME_CATALOG_ERROR, RUNTIME_PROFILES

        if RUNTIME_CATALOG_ERROR is None:
            groups["speech_runtime"] = [
                p.component_id for p in RUNTIME_PROFILES.values()
                if getattr(p, "component_id", "") == "speech-runtime:qwen-transformers-4.57.6"]
    except Exception:
        pass
    groups["hunspell"] = [entry.component_id for entry in INSTALLABLE_HUNSPELL_ENTRIES]
    return groups


def bundled_fallback_ids() -> frozenset[str]:
    """Component ids the shipped fallback manifest offers (ids only; fails closed)."""
    import json

    from subforge_app.components.providers import BUNDLED_FALLBACK_MANIFEST_PATH

    try:
        data = json.loads(BUNDLED_FALLBACK_MANIFEST_PATH.read_text(encoding="utf-8"))
        components = data["components"]
        if data.get("schema") != 1 or not isinstance(components, list):
            return frozenset()
        ids = [entry["id"] for entry in components]
        return frozenset(ids) if len(ids) == len(set(ids)) else frozenset()
    except Exception:
        return frozenset()


class _Component:
    def __init__(self, component_id: str, group: str) -> None:
        from gui.component_update_presenter import ComponentUpdatePresenter

        self.component_id = component_id
        self.group = group
        self.presenter = ComponentUpdatePresenter(component_id)
        self.service: Any = None
        self.operation_id: str | None = None
        self.running = 0  # command threads in flight
        self.resolving = False
        self.fallback_asked: set[str] = set()
        self.in_batch = False  # the running check belongs to "check all" (official source only)
        #: Official version history (C04): ``state`` idle/loading/ready; ``choices`` None = latest only.
        self.versions: dict[str, Any] = {"state": "idle", "choices": ()}
        self.versions_token: Any = None
        self.versions_request = 0
        #: Wall-clock time (epoch seconds) of the last local inventory or official check of this component; 0 = never.
        self.checked_at = 0.0


class ComponentsDomain:
    def __init__(
        self,
        *,
        decisions: Any,
        accepts_tasks: Callable[[], bool],
        service_factory: Callable[..., Any] | None = None,
        resolver: Any = None,
        groups: dict[str, list[str]] | None = None,
        unavailable: dict[str, str] | None = None,
        fallback_ids: frozenset[str] | None = None,
        on_installed: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        settings: Any = None,
        wall_clock: Callable[[], float] = time.time,
        opencode_path: Path | None = None,
        opencode_install: Callable[..., str] | None = None,
        opencode_version: Callable[[Any], str] | None = None,
    ) -> None:
        self._settings = settings
        self._wall_clock = wall_clock
        self._opencode_path = opencode_path
        self._opencode_install = opencode_install
        self._opencode_version = opencode_version
        self._decisions = decisions
        self._accepts_tasks = accepts_tasks
        self._service_factory = service_factory
        self._resolver = resolver
        self._resolver_injected = resolver is not None
        self._groups = groups if groups is not None else component_groups()
        self._unavailable = dict(unavailable) if unavailable is not None else (
            component_group_problems() if groups is None else {})
        self._fallback_ids = fallback_ids if fallback_ids is not None else bundled_fallback_ids()
        self._on_installed = on_installed
        self._clock = clock
        self._components: dict[str, _Component] = {}
        for group, ids in self._groups.items():
            for component_id in ids:
                self._components[component_id] = _Component(component_id, group)
        self._events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._threads: set[threading.Thread] = set()
        self._resolve_lock = threading.Lock()
        self._changed: set[str] = set()
        self._notices: list[dict[str, Any]] = []
        self._revision = 0
        self._last_emit = -1e9
        self._closed = False
        self._stale_cancelled: set[tuple[int, str]] = set()
        #: "Check all" (C02/C03): ``{"origin", "queue", "pending", "results", "wait"}`` while it runs.
        self._batch: dict[str, Any] | None = None
        self._check_summary = ""
        self._auto_armed = False
        self._last_auto_eval = -1e9
        self._updates_changed = False
        self._opencode_changed = False
        self._links_cache: dict[str, str] = {}
        self._opencode: dict[str, Any] = {"status": "", "busy": False, "installing": False, "level": "", "message": "",
                                          "cancel": None}

    # ---- registration -----------------------------------------------------------------------
    def registration(self) -> DomainRegistration:
        methods = {
            "components.state": self.state,
            "components.resolve": self.resolve,
            "components.check": self.check,
            "components.install": self.install,
            "components.cancel": self.cancel,
            "components.retry_official": self.retry_official,
            "components.approve_fallback": self.approve_fallback,
            "components.import_local": self.import_local,
            "components.check_all": self.check_all,
            "components.set_auto_check": self.set_auto_check,
            "components.set_override": self.set_override,
            "components.versions": self.versions,
            "components.details": self.details,
            "components.links": self.links,
            "components.opencode": self.opencode_action,
        }
        return DomainRegistration(
            name="components", prefixes=("components.",), methods=methods,
            side_effect_methods=frozenset(set(methods) - {"components.state", "components.details", "components.links"}),
            tick=self.tick, stop=self.stop, close=self.close,
            busy=lambda: any(c.running for c in self._components.values()) or bool(self._opencode["busy"])
            or self._batch is not None,
        )

    # ---- helpers ----------------------------------------------------------------------------
    def _resolver_obj(self) -> Any:
        if self._resolver is None:
            from subforge_app.components import configured_component_resolver

            self._resolver = configured_component_resolver()
        return self._resolver

    def _comp(self, payload: dict) -> _Component:
        component = self._components.get(payload.get("component_id")) if isinstance(payload.get("component_id"), str) else None
        if component is None:
            raise ProtocolError("component_not_found", "未知的组件。")
        return component

    def _spawn(self, name: str, target: Callable[[], None]) -> None:
        def run() -> None:
            try:
                target()
            except Exception:
                logger.exception("组件后台任务异常")

        thread = threading.Thread(target=run, name=f"components-{name}", daemon=True)
        self._threads.add(thread)
        thread.start()

    def _mark(self, component_id: str) -> None:
        self._changed.add(component_id)
        self._revision += 1

    @staticmethod
    def _enum(value: Any) -> str:
        return getattr(value, "value", "") if value is not None else ""

    def view(self, component: _Component) -> dict[str, Any]:
        state = component.presenter.view_state
        snapshot = component.presenter.snapshot
        phase = self._enum(state.operation_phase)
        consent = phase == "upstream_failed_awaiting_consent"
        busy = component.running > 0 or phase in {
            "querying_upstream", "querying_fallback", "downloading", "verifying", "installing", "cancelling"}
        health = self._enum(state.health)
        error_text = state.error_summary or ""
        return {
            "component_id": component.component_id, "group": component.group, "name": state.name,
            "description": state.description, "status": state.status_text, "summary": state.summary_text,
            "badge": state.badge_text, "source": state.current_source_text, "candidate_source": state.candidate_source_text,
            "installed_version": state.installed_version or "", "available_version": state.available_version or "",
            "health": self._enum(state.health), "resolution": self._enum(state.resolution_source),
            "path": state.resolution_path or state.managed_path or "",
            "phase": phase, "operation_id": state.operation_id or "",
            "primary_action": self._enum(state.primary_action),
            "secondary_actions": [self._enum(a) for a in state.secondary_actions],
            "cancellable": bool(state.cancellable) and not state.committing, "committing": bool(state.committing),
            "show_progress": bool(state.show_progress), "progress": state.progress_percent,
            "indeterminate": bool(state.indeterminate), "bytes_done": int(state.bytes_done),
            "bytes_total": state.bytes_total, "total_size": int(state.total_size),
            "speed_bps": float(state.speed_bps), "eta_seconds": state.eta_seconds,
            "error": state.error_summary or "", "error_details": (state.error_details or "")[:1500],
            "import_enabled": bool(state.import_enabled),
            "awaiting_consent": consent, "consent_error": (snapshot.error or "")[:600] if consent and snapshot else "",
            "can_fallback": consent and component.component_id in self._fallback_ids,
            "busy": busy, "resolving": component.resolving,
            "severity": self._severity(phase, health, error_text, consent, busy, component.resolving,
                                       self._enum(state.disposition), self._enum(state.resolution_source)),
            "last_checked_at": component.checked_at,
            "requested_version": (snapshot.requested_version or "") if snapshot is not None else "",
            "versions": self._versions_view(component),
            "has_links": self._links_kind(component.component_id) != "none",
        }

    @staticmethod
    def _severity(phase: str, health: str, error: str, consent: bool, busy: bool, resolving: bool,
                  disposition: str, resolution: str) -> str:
        """How the row looks: ``error`` (failed check/install, broken files), ``warn`` (needs a decision or an action:
        fallback consent, update or repair), ``info`` (working, not yet looked at, or simply not installed) or ``ok``."""
        if consent:
            return "warn"  # the official source failed and the user decides: the error is the question, not a dead end
        if phase == "failed" or error or health == "invalid":
            return "error"
        if busy or resolving:
            return "info"
        if disposition in {"repair_needed", "update_available"}:
            return "warn"
        if not resolution or disposition == "missing" or resolution == "missing" or health == "missing":
            return "info"  # not looked at yet, or simply not installed: a normal state, not a warning
        return "ok"

    @staticmethod
    def _versions_view(component: _Component) -> dict[str, Any]:
        info = component.versions
        choices = info["choices"]
        return {"state": info["state"], "latest_only": info["state"] == "ready" and choices is None,
                "choices": [{"version": c.version, "label": c.label} for c in (choices or ())]}

    def state(self, payload: dict | None = None) -> dict[str, Any]:
        return {
            "revision": self._revision,
            "groups": [{"key": key, "title": GROUP_TITLES[key], "selector": key in SELECTOR_GROUPS,
                        "unavailable": self._unavailable.get(key, "") if not ids else "",
                        "items": [self.view(self._components[i]) for i in ids]}
                       for key, ids in self._groups.items() if ids or key in self._unavailable],
            "updates": self._updates_view(),
            "opencode": self._opencode_view(),
        }

    # ---- settings views (C01/C03) -----------------------------------------------------------------
    def _updates_view(self) -> dict[str, Any]:
        section = self._settings.group("component_updates") if self._settings is not None else {}
        overrides = self._settings.values().get("component_overrides") if self._settings is not None else {}
        enabled = section.get("auto_check_enabled")
        interval = section.get("interval_hours")

        def stamp(key: str) -> float:
            value = section.get(key)
            return float(value) if type(value) in {int, float} and value >= 0 else 0.0

        return {
            "available": self._settings is not None,
            "auto_check_enabled": enabled if isinstance(enabled, bool) else True,
            "interval_hours": min(168, max(1, interval)) if type(interval) is int else 24,
            "last_attempt_at": stamp("last_attempt_at"), "last_success_at": stamp("last_success_at"),
            "checking": self._batch is not None, "summary": self._check_summary,
            "overrides": {str(k): str(v) for k, v in overrides.items()} if isinstance(overrides, dict) else {},
        }

    def _require_settings(self) -> Any:
        if self._settings is None:
            raise ProtocolError("settings_unavailable", "此宿主没有接入设置，不能保存组件偏好。")
        return self._settings

    def set_auto_check(self, payload: dict) -> dict[str, Any]:
        """C03: the automatic-check switch and its period (hours), saved in the complete settings transaction."""
        settings = self._require_settings()
        changes: dict[str, Any] = {}
        if "enabled" in payload:
            if type(payload["enabled"]) is not bool:
                raise ProtocolError("invalid_setting", "自动检查必须是开关值。")
            changes["auto_check_enabled"] = payload["enabled"]
        if "interval_hours" in payload:
            hours = payload["interval_hours"]
            if type(hours) is not int or not 1 <= hours <= 168:
                raise ProtocolError("invalid_setting", "检查周期必须是 1 到 168 小时。")
            changes["interval_hours"] = hours
        if not changes:
            raise ProtocolError("invalid_argument", "请提供自动检查开关或周期。")
        settings.update_groups({"component_updates": changes})
        self._last_auto_eval = -1e9  # the next tick re-evaluates the schedule with the new values
        self._updates_changed = True
        return {"updates": self._updates_view()}

    def set_override(self, payload: dict) -> dict[str, Any]:
        """C01: choose or clear the global default FFmpeg (``component_overrides``)."""
        settings = self._require_settings()
        component_id, path = payload.get("component_id", "ffmpeg"), payload.get("path")
        if component_id != "ffmpeg":
            raise ProtocolError("invalid_argument", "目前只能设置全局默认 FFmpeg。")
        if path is not None:
            if not isinstance(path, str) or not os.path.isabs(path) or len(path) > 1024 or "\x00" in path \
                    or not Path(path).is_file():
                raise ProtocolError("invalid_argument", "请选择存在的 ffmpeg 可执行文件（绝对路径）。")
        overrides = settings.values().get("component_overrides")
        updated = {str(k): str(v) for k, v in overrides.items()} if isinstance(overrides, dict) else {}
        if path:
            updated[component_id] = path
        else:
            updated.pop(component_id, None)
        settings.set_values({"component_overrides": updated})
        if not self._resolver_injected:
            self._resolver = None  # re-created lazily so it reads the saved overrides again
        if component_id in self._components:
            self.resolve({"component_ids": [component_id]})
        if self._on_installed is not None:
            try:
                self._on_installed(component_id)  # new tasks (online video, covers) pick the tool up
            except Exception:
                logger.exception("组件路径回调失败")
        self._updates_changed = True
        return {"updates": self._updates_view(),
                "message": "新的任务将使用所选 FFmpeg。" if path else "已恢复使用已安装的 FFmpeg。"}

    # ---- local resolution (file list and sizes only) ---------------------------------------
    def resolve(self, payload: dict) -> dict[str, Any]:
        ids = payload.get("component_ids")
        if ids is None:
            ids = [i for i in self._components if self._components[i].group in {"tools", "whisper"}]
        if not isinstance(ids, list) or len(ids) > 400 or any(i not in self._components for i in ids):
            raise ProtocolError("invalid_argument", "组件列表无效。")
        todo = [i for i in ids if not self._components[i].resolving]
        for component_id in todo:
            self._components[component_id].resolving = True
            self._mark(component_id)
        if todo:
            def work() -> None:
                with self._resolve_lock:  # one local inventory pass at a time
                    for component_id in todo:
                        try:
                            result = self._resolver_obj().resolve(component_id)
                            self._events.put(("resolved", component_id, result, None))
                        except Exception as error:
                            self._events.put(("resolved", component_id, None, error))

            self._spawn("resolve", work)
        return {"started": len(todo)}

    # ---- operations -------------------------------------------------------------------------
    def _make_service(self, component: _Component) -> Any:
        holder: list[Any] = []

        def callback(snapshot: Any) -> None:
            self._events.put(("snapshot", component.component_id, holder[0] if holder else None, snapshot))

        if self._service_factory is not None:
            service = self._service_factory(callback=callback)
        else:
            from subforge_app.components import ComponentService

            service = ComponentService(callback=callback)
        holder.append(service)
        return service

    def _require_accepting(self) -> None:
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能开始新的组件操作。")

    def _retire(self, component: _Component) -> None:
        """Cancel the operation a new check replaces; a late snapshot of it is then ignored."""
        service, operation_id = component.service, component.operation_id
        component.service = None
        component.operation_id = None
        if service is None or operation_id is None:
            return
        try:
            from subforge_app.components import OperationPhase

            if service.snapshot(operation_id).phase not in {OperationPhase.COMPLETE, OperationPhase.FAILED,
                                                            OperationPhase.CANCELLED}:
                self._spawn("retire", lambda: service.cancel(operation_id))
        except Exception:
            pass

    def _run(self, component: _Component, name: str, operation: Callable[[], Any]) -> None:
        component.running += 1
        service = component.service

        def work() -> None:
            try:
                snapshot = operation()
                self._events.put(("done", component.component_id, service, snapshot, None))
            except Exception as error:
                self._events.put(("done", component.component_id, service, None, error))

        self._spawn(name, work)

    def _busy_guard(self, component: _Component) -> None:
        if component.running:
            raise ProtocolError("task_running", "该组件正在处理上一个操作，请稍候。")

    def check(self, payload: dict) -> dict[str, Any]:
        self._require_accepting()
        component = self._comp(payload)
        self._busy_guard(component)
        version = payload.get("version")
        if version is not None and (not isinstance(version, str) or not version):
            raise ProtocolError("invalid_argument", "版本无效。")
        self._start_check(component, version, official_only=False)
        return {"started": True, "component": self.view(component)}

    def _start_check(self, component: _Component, version: str | None, *, official_only: bool) -> None:
        if not official_only:
            self._batch_result(component.component_id, "skipped_busy")  # a hand-started check replaces the batch's
        self._retire(component)
        component.presenter.clear_operation()
        component.in_batch = official_only
        service = self._make_service(component)
        component.service = service
        fallback = (not official_only) and component.component_id in self._fallback_ids and version is None
        kwargs: dict[str, Any] = {"fallback_available": fallback}
        if version is not None:
            kwargs["version"] = version
        self._run(component, "check", lambda: service.check(component.component_id, **kwargs))
        self._mark(component.component_id)

    def _ready_service(self, component: _Component) -> tuple[Any, str, Any]:
        presenter = component.presenter
        snapshot = presenter.snapshot
        if component.service is None or component.operation_id is None or snapshot is None \
                or presenter.current_operation_id != component.operation_id:
            raise ProtocolError("invalid_task_state", "请先检查该组件。")
        return component.service, component.operation_id, snapshot

    def install(self, payload: dict) -> dict[str, Any]:
        """Install / update / repair after a READY check (the action the card offers)."""
        self._require_accepting()
        component = self._comp(payload)
        self._busy_guard(component)
        service, operation_id, snapshot = self._ready_service(component)
        if self._enum(snapshot.phase) != "ready" or self._enum(component.presenter.view_state.primary_action) not in INSTALL_ACTIONS:
            raise ProtocolError("invalid_task_state", "该组件当前没有可执行的安装操作。")
        self._run(component, "install", lambda: service.install(operation_id))
        self._mark(component.component_id)
        return {"started": True, "component": self.view(component)}

    def import_local(self, payload: dict) -> dict[str, Any]:
        self._require_accepting()
        component = self._comp(payload)
        self._busy_guard(component)
        service, operation_id, snapshot = self._ready_service(component)
        paths = payload.get("paths")
        if not component.presenter.view_state.import_enabled or self._enum(snapshot.phase) != "ready":
            raise ProtocolError("invalid_task_state", "请先成功检查组件，才能导入离线制品。")
        if not isinstance(paths, list) or not paths or len(paths) > 50 or any(not isinstance(p, str) for p in paths):
            raise ProtocolError("invalid_argument", "请选择离线制品文件。")
        self._run(component, "install-local", lambda: service.install_from_local_artifacts(operation_id, paths))
        self._mark(component.component_id)
        return {"started": True, "component": self.view(component)}

    def cancel(self, payload: dict) -> dict[str, Any]:
        component = self._comp(payload)
        service, operation_id, _snapshot = self._ready_service(component)
        if not component.presenter.view_state.cancellable:
            raise ProtocolError("invalid_task_state", "当前阶段不能取消。")
        self._run(component, "cancel", lambda: service.cancel(operation_id))
        return {"started": True, "component": self.view(component)}

    def _require_consent_phase(self, component: _Component) -> tuple[Any, str]:
        service, operation_id, snapshot = self._ready_service(component)
        if self._enum(snapshot.phase) != "upstream_failed_awaiting_consent":
            raise ProtocolError("invalid_task_state", "该组件没有等待确认的来源失败。")
        return service, operation_id

    def retry_official(self, payload: dict) -> dict[str, Any]:
        self._require_accepting()
        component = self._comp(payload)
        self._busy_guard(component)
        service, operation_id = self._require_consent_phase(component)
        self._run(component, "retry", lambda: service.retry_official(operation_id))
        return {"started": True, "component": self.view(component)}

    def approve_fallback(self, payload: dict) -> dict[str, Any]:
        """Use the bundled fallback for THIS operation only, after a fresh user decision."""
        self._require_accepting()
        component = self._comp(payload)
        self._busy_guard(component)
        service, operation_id = self._require_consent_phase(component)
        if component.component_id not in self._fallback_ids:
            raise ProtocolError("fallback_unavailable", "该组件没有可用的兜底来源。")
        scope = f"components:fallback:{operation_id}"
        if "decision_id" not in payload:
            snapshot = component.presenter.snapshot
            decision = self._decisions.create(scope, ("proceed", "cancel"), lifetime=300)
            return {"status": "needs_decision", "decision": decision, "kind": "fallback",
                    "message": "官方来源暂时不可用：" + ((snapshot.error or "未知错误")[:300] if snapshot else "未知错误"),
                    "warnings": ["兜底来源不是官方发布渠道；下载的文件仍会按清单中的大小和 SHA-256 校验，校验失败不会安装。",
                                 "此同意只对这一次操作有效，下次官方来源失败时会重新询问。"],
                    "labels": {"proceed": "使用兜底来源"}}
        choice = self._decisions.consume(payload["decision_id"], scope)
        if choice == "cancel":
            return {"status": "cancelled"}
        self._run(component, "fallback", lambda: service.approve_fallback(operation_id))
        return {"status": "started", "component": self.view(component)}

    # ---- check all / automatic check (C02, C03) -------------------------------------------------
    def check_all(self, payload: dict | None = None) -> dict[str, Any]:
        """Official-source check of every component: never installs, never offers the fallback."""
        self._require_accepting()
        if self._batch is not None:
            raise ProtocolError("task_running", "正在检查全部组件，请稍候。")
        self._start_batch("manual")
        return {"started": True, "updates": self._updates_view()}

    def _is_active(self, component: _Component) -> bool:
        phase = self._enum(component.presenter.view_state.operation_phase)
        return component.running > 0 or phase in BUSY_PHASES

    def _start_batch(self, origin: str) -> None:
        ids = list(self._components)
        self._batch = {"origin": origin, "queue": [], "pending": set(ids), "results": {}, "wait": set()}
        self._check_summary = "正在检查全部组件…"
        # The verdict compares with the local inventory (file list and sizes only), so resolve what is not yet.
        unresolved = [i for i in ids if self._components[i].presenter.resolved is None and not self._components[i].resolving]
        if unresolved:
            self.resolve({"component_ids": unresolved})
        for component_id in ids:
            if self._is_active(self._components[component_id]):
                self._batch_result(component_id, "skipped_busy")
            elif self._batch is not None:
                self._batch["queue"].append(component_id)
        self._updates_changed = True
        self._pump_batch()

    def _pump_batch(self) -> None:
        batch = self._batch
        while batch is not None and batch["queue"]:
            active = sum(1 for i in batch["pending"] if self._components[i].in_batch and self._components[i].running)
            if active >= BATCH_CONCURRENCY:
                return
            component_id = batch["queue"].pop(0)
            try:
                self._start_check(self._components[component_id], None, official_only=True)
            except Exception:
                logger.exception("批量检查组件失败")
                self._batch_result(component_id, "failed")
            batch = self._batch

    def _batch_result(self, component_id: str, category: str) -> None:
        batch = self._batch
        if batch is None or component_id not in batch["pending"]:
            return
        batch["pending"].discard(component_id)
        batch["wait"].discard(component_id)
        batch["results"][component_id] = category
        if component_id in batch["queue"]:
            batch["queue"].remove(component_id)
        if not batch["pending"]:
            self._finish_batch()

    def _batch_observe(self, component: _Component) -> None:
        """Classify a batch component once its check reached a final phase."""
        batch = self._batch
        component_id = component.component_id
        if batch is None or not component.in_batch or component_id not in batch["pending"]:
            return
        presenter = component.presenter
        snapshot = presenter.snapshot
        phase = self._enum(snapshot.phase) if snapshot is not None else ""
        if phase == "ready":
            if presenter.resolved is None:
                if component.resolving:
                    batch["wait"].add(component_id)  # compare after the local inventory is known
                else:
                    self._batch_result(component_id, "failed")
                return
            disposition = self._enum(presenter.view_state.disposition)
            self._batch_result(component_id, "updates" if disposition == "update_available"
                               else "latest" if disposition == "up_to_date" else "pending_install")
        elif phase in {"failed", "cancelled"}:
            self._batch_result(component_id, "failed")
        elif phase == "upstream_failed_awaiting_consent":
            service, operation_id = component.service, component.operation_id
            if service is not None and operation_id is not None:  # fail closed: a batch never uses the fallback
                self._spawn("batch-cancel", lambda: service.cancel(operation_id))
            self._batch_result(component_id, "failed")

    def _batch_resolved(self, component: _Component) -> None:
        batch = self._batch
        if batch is not None and component.component_id in batch["wait"]:
            batch["wait"].discard(component.component_id)
            self._batch_observe(component)

    def _finish_batch(self) -> None:
        batch, self._batch = self._batch, None
        if batch is None:
            return
        counts = {key: sum(1 for value in batch["results"].values() if value == key)
                  for key in ("updates", "latest", "pending_install", "failed", "skipped_busy")}
        self._check_summary = (f"刚刚检查：有更新 {counts['updates']} · 已最新 {counts['latest']} · "
                               f"缺失或待安装 {counts['pending_install']} · 失败或取消 {counts['failed']} · "
                               f"忙碌跳过 {counts['skipped_busy']}")
        if batch["origin"] == "auto":
            if batch["results"] and not counts["failed"] and not counts["skipped_busy"] and self._settings is not None:
                try:
                    self._settings.update_groups({"component_updates": {"last_success_at": self._wall_clock()}})
                except ProtocolError:
                    logger.warning("记录组件自动检查结果失败")
            if counts["updates"]:
                self._notices.append({"event": "components.notice", "critical": True, "payload": {
                    "component_id": "", "level": "info",
                    "message": f"发现组件更新：有更新 {counts['updates']} 个，请在列表中查看后手动更新。"}})
        else:
            self._notices.append({"event": "components.notice", "critical": True, "payload": {
                "component_id": "", "level": "info", "message": "检查全部完成。" + self._check_summary}})
        self._updates_changed = True

    def start_auto_check(self) -> None:
        """Arm the scheduled automatic check (only the real host does; tests never reach the network)."""
        self._auto_armed = True
        self._last_auto_eval = self._clock()  # the first evaluation comes a little after start-up

    def _evaluate_auto_check(self, now: float) -> None:
        if not self._auto_armed or self._settings is None or self._batch is not None or self._closed:
            return
        if now - self._last_auto_eval < AUTO_CHECK_EVALUATE_SECONDS:
            return
        self._last_auto_eval = now
        if not self._accepts_tasks():
            return
        view = self._updates_view()
        if not view["auto_check_enabled"]:
            return
        wall = self._wall_clock()
        if view["last_success_at"] > 0 and wall - view["last_success_at"] < view["interval_hours"] * 3600:
            return
        if view["last_attempt_at"] > 0 and wall - view["last_attempt_at"] < AUTO_CHECK_RETRY_SECONDS:
            return
        try:
            self._settings.update_groups({"component_updates": {"last_attempt_at": wall}})
        except ProtocolError:
            logger.warning("记录组件自动检查时间失败")
            return
        self._start_batch("auto")

    # ---- official version history (C04) -----------------------------------------------------------
    def versions(self, payload: dict) -> dict[str, Any]:
        """Load the verified official history of one component (the card's version drop-down)."""
        self._require_accepting()
        component = self._comp(payload)
        info = component.versions
        if info["state"] == "loading" or (info["state"] == "ready" and not payload.get("refresh")):
            return {"started": False, "component": self.view(component)}
        from subforge_app.components.transfer import CancellationToken

        component.versions_request += 1
        request, token = component.versions_request, CancellationToken()
        component.versions_token = token
        info["state"] = "loading"
        service = self._make_service(component)
        component_id = component.component_id

        def work() -> None:
            try:
                method = getattr(service, "available_versions", None)
                result = method(component_id, cancellation_token=token) if callable(method) else None
                self._events.put(("versions", component_id, request, result, None))
            except Exception as error:
                self._events.put(("versions", component_id, request, None, error))

        self._spawn("versions", work)
        self._mark(component_id)
        return {"started": True, "component": self.view(component)}

    def _apply_versions(self, component: _Component, request: int, result: Any, error: Exception | None) -> None:
        from subforge_app.components import ComponentVersionChoice

        if request != component.versions_request:
            return
        component.versions_token = None
        if error is None and isinstance(result, (tuple, list)) and all(isinstance(i, ComponentVersionChoice) for i in result):
            component.versions = {"state": "ready", "choices": tuple(result)}
        else:  # like the Qt card: a source without verifiable history offers the latest version only
            component.versions = {"state": "ready", "choices": None}

    # ---- links and full details (C06, C07) --------------------------------------------------------
    def _links_kind(self, component_id: str) -> str:
        cached = self._links_cache.get(component_id)
        if cached is not None:
            return cached
        kind = "none"
        try:
            from subforge_app.components.speech_models import speech_model_entry_for_component

            if speech_model_entry_for_component(component_id) is not None:
                kind = "model"
            elif component_id.startswith("speech-runtime:"):
                kind = "runtime"
        except Exception:
            kind = "none"
        self._links_cache[component_id] = kind
        return kind

    def links(self, payload: dict) -> dict[str, Any]:
        """Official model page / file and runtime download links from the catalogs (read-only)."""
        component = self._comp(payload)
        kind = self._links_kind(component.component_id)
        if kind == "model":
            from subforge_app.components.speech_models import speech_model_entry_for_component

            entry = speech_model_entry_for_component(component.component_id)
            return {"kind": "model", "title": entry.repository.rsplit("/", 1)[-1], "page_url": entry.model_page_url,
                    "repository": entry.repository, "revision": entry.revision, "license": entry.license_name,
                    "license_url": entry.license_url,
                    "files": [{"filename": f.filename, "url": f.url, "size": int(f.size), "sha256": f.sha256}
                              for f in entry.files]}
        if kind == "runtime":
            from subforge_app.components.runtime_catalog import RUNTIME_PROFILES

            profile = next((item for item in RUNTIME_PROFILES.values() if item.component_id == component.component_id), None)
            if profile is not None:
                return {"kind": "runtime", "title": component.presenter.view_state.name, "page_url": "",
                        "files": [{"filename": getattr(f, "filename", ""), "url": getattr(f, "url", ""),
                                   "size": int(getattr(f, "size", 0) or 0), "sha256": getattr(f, "sha256", ""),
                                   "license": str(getattr(f, "license", ""))}
                                  for f in profile.files if getattr(f, "filename", "") and getattr(f, "url", "")]}
        return {"kind": "none", "title": component.presenter.view_state.name, "page_url": "", "files": []}

    @staticmethod
    def _short_hash(value: str) -> str:
        return value if len(value) <= 16 else f"{value[:12]}…{value[-4:]}"

    def details(self, payload: dict) -> dict[str, Any]:
        """The full, read-only facts of one component: paths, package identity, candidate, license, error."""
        component = self._comp(payload)
        presenter = component.presenter
        state, resolved, snapshot = presenter.view_state, presenter.resolved, presenter.snapshot
        spec = resolved.spec if resolved is not None else None
        managed = resolved.managed_package if resolved is not None else None
        candidate = snapshot.candidate if snapshot is not None else None
        phase = self._enum(state.operation_phase)
        identity = managed.package_identity if managed is not None else None
        summary = "-"
        if identity:
            artifacts = identity.get("artifacts") if isinstance(identity, dict) else None
            if isinstance(artifacts, (list, tuple)):
                parts = [f"{a.get('filename') or '?'}: {self._short_hash(str(a.get('sha256') or ''))}"
                         for a in artifacts if isinstance(a, dict)]
                summary = "；".join(parts) or "已验证"
            else:
                summary = "已验证"
        try:
            identity_json = json.dumps(identity, ensure_ascii=False, indent=2, sort_keys=True, default=str)[:6000] if identity else ""
        except (TypeError, ValueError):
            identity_json = ""
        license_info = getattr(candidate, "license", None)
        consent = phase == "upstream_failed_awaiting_consent"
        from_fallback = candidate is not None and getattr(candidate.source_kind, "name", "") == "FALLBACK"
        return {
            "component_id": component.component_id, "name": state.name, "description": state.description,
            "kind": KIND_TEXT.get(self._enum(spec.kind), self._enum(spec.kind)) if spec is not None else "-",
            "source": state.current_source_text, "health": self._enum(state.health) or "-",
            "path": state.resolution_path or "", "version": state.installed_version or "",
            "managed_path": state.managed_path or "",
            "managed_version": managed.version if managed is not None else "",
            "managed_identity": summary, "managed_identity_json": identity_json,
            "candidate_version": candidate.version if candidate is not None else (state.available_version or ""),
            "candidate_source": state.candidate_source_text,
            "total_size": int(state.total_size), "phase": phase, "phase_text": PHASE_TEXT.get(phase, phase),
            "operation_id": state.operation_id or "", "committing": bool(state.committing),
            "cancellable": bool(state.cancellable),
            "artifacts": [{"filename": a.filename, "size": int(a.size), "source_type": a.source_type,
                           "sha256": a.sha256, "url": a.url} for a in (candidate.artifacts if candidate else ())],
            "license": ({"name": str(getattr(license_info, "name", "")), "url": str(getattr(license_info, "url", ""))}
                        if license_info is not None else None),
            "fallback_note": bool(from_fallback or consent),
            "error": redact_text(state.error_details or "")[:DETAIL_ERROR_LIMIT],
        }

    # ---- OpenCode CLI card (C05) ------------------------------------------------------------------
    def _opencode_file(self) -> Path:
        if self._opencode_path is not None:
            return Path(self._opencode_path)
        from subforge_app import local_data_paths

        return Path(local_data_paths.OPENCODE_CLI_PATH)

    def _opencode_view(self) -> dict[str, Any]:
        info, path = self._opencode, self._opencode_file()
        try:
            installed = path.is_file()  # existence only: the payload is never read or hashed
        except OSError:
            installed = False
        return {"status": info["status"] or ("已放置，待检查" if installed else "未安装"), "busy": bool(info["busy"]),
                "installing": bool(info["installing"]), "level": info["level"], "message": info["message"],
                "folder": str(path.parent), "installed": installed}

    def opencode_action(self, payload: dict) -> dict[str, Any]:
        """``check`` / ``install`` / ``cancel`` / ``import`` (path of an official opencode.exe)."""
        action = payload.get("action")
        info = self._opencode
        if action == "cancel":
            cancel = info["cancel"]
            if info["busy"] and info["installing"] and cancel is not None:
                cancel.set()
                info["status"] = "正在取消安装"
                self._opencode_changed = True
            return {"opencode": self._opencode_view()}
        if action not in {"check", "install", "import"}:
            raise ProtocolError("invalid_argument", "OpenCode CLI 操作只能是检查、安装、导入或取消安装。")
        self._require_accepting()
        if info["busy"]:
            raise ProtocolError("task_running", "OpenCode CLI 正在处理上一个操作，请稍候。")
        source = None
        if action == "import":
            source = payload.get("path")
            if not isinstance(source, str) or not os.path.isabs(source) or not Path(source).is_file() \
                    or Path(source).suffix.lower() != ".exe":
                raise ProtocolError("invalid_argument", "请选择官方 opencode.exe 文件。")
        self._start_opencode(action, source)
        return {"opencode": self._opencode_view()}

    def _start_opencode(self, action: str, source: str | None) -> None:
        cancel = threading.Event()
        info = self._opencode
        info.update(busy=True, installing=action == "install", cancel=cancel, level="", message="",
                    status={"install": "正在安装", "import": "正在导入"}.get(action, "正在检查版本"))
        self._opencode_changed = True
        target = self._opencode_file()

        def progress(text: object) -> None:
            self._events.put(("opencode_status", "", str(text)[:200]))

        def work() -> None:
            try:
                if action == "import":
                    self._opencode_copy(Path(source), target)
                if action == "install":
                    installer = self._opencode_install
                    if installer is None:
                        from subforge_app.components.opencode_cli_install import install_opencode_cli as installer
                    version = installer(stop_checker=cancel.is_set, on_progress=progress)
                else:
                    version = self._opencode_probe(cancel)
                self._events.put(("opencode_done", "", "success", f"已就绪 · v{version}"))
            except Exception as error:
                level, message = self._opencode_failure(error)
                self._events.put(("opencode_done", "", level, message))

        self._spawn("opencode", work)

    def _opencode_probe(self, cancel: threading.Event) -> str:
        if self._opencode_version is not None:
            return self._opencode_version(cancel)
        from core.llm.opencode_cli import OpenCodeCLIClient

        client = OpenCodeCLIClient()
        try:
            return client.version()
        finally:
            client.close()

    @staticmethod
    def _opencode_copy(source: Path, target: Path) -> None:
        import shutil

        target.parent.mkdir(parents=True, exist_ok=True)
        if source.resolve() == target.resolve():
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                with source.open("rb") as origin:
                    shutil.copyfileobj(origin, stream)
            os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _opencode_failure(error: Exception) -> tuple[str, str]:
        try:
            from subforge_app.components.opencode_cli_install import OpenCodeInstallCancelled, OpenCodeInstallError
        except Exception:
            OpenCodeInstallCancelled = OpenCodeInstallError = ()  # type: ignore[assignment]
        if OpenCodeInstallCancelled and isinstance(error, OpenCodeInstallCancelled):
            return "warning", "安装已取消，原 CLI 保留"
        if OpenCodeInstallError and isinstance(error, OpenCodeInstallError):
            return "error", redact_text(str(error))[:300]
        if isinstance(error, OSError):
            return "error", "导入失败，请确认文件可读取且 CLI 未被占用"
        return "error", "检查失败，请确认已安装 OpenCode v2 CLI"

    # ---- tick -------------------------------------------------------------------------------
    def tick(self) -> list[dict[str, Any]]:
        for _ in range(500):
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            try:
                self._apply(event)
            except Exception:
                logger.exception("处理组件事件失败")
        self._threads = {t for t in self._threads if t.is_alive()}
        now = self._clock()
        self._pump_batch()
        self._evaluate_auto_check(now)
        events, self._notices = self._notices, []
        if (self._changed or self._updates_changed or self._opencode_changed) and now - self._last_emit >= EMIT_INTERVAL_SECONDS:
            ids, self._changed = self._changed, set()
            payload: dict[str, Any] = {"revision": self._revision,
                                       "items": [self.view(self._components[i]) for i in sorted(ids)]}
            if self._updates_changed:
                payload["updates"] = self._updates_view()
            if self._opencode_changed:
                payload["opencode"] = self._opencode_view()
            self._updates_changed = self._opencode_changed = False
            events.append({"event": "components.changed", "critical": False, "payload": payload})
            self._last_emit = now
        return events

    def _apply(self, event: tuple) -> None:
        kind, component_id = event[0], event[1]
        if kind == "opencode_status":
            self._opencode["status"] = str(event[2])
            self._opencode_changed = True
            return
        if kind == "opencode_done":
            _tag, _cid, level, message = event
            self._opencode.update(busy=False, installing=False, cancel=None, level=level, message=message,
                                  status=message)
            self._opencode_changed = True
            return
        component = self._components.get(component_id)
        if component is None:
            return
        if kind == "resolved":
            component.resolving = False
            _tag, _cid, result, error = event
            if error is not None:
                component.presenter.set_resolution_error("本地检查失败：" + str(error)[:200])
            else:
                component.presenter.apply_resolution(result)
                component.checked_at = self._wall_clock()
            self._batch_resolved(component)
        elif kind == "versions":
            self._apply_versions(component, event[2], event[3], event[4])
        elif kind == "snapshot":
            self._apply_snapshot(component, event[2], event[3])
            self._batch_observe(component)
        elif kind == "done":
            component.running = max(0, component.running - 1)
            _tag, _cid, service, snapshot, error = event
            if error is not None and service is component.service:
                from subforge_app.components import OperationPhase  # noqa: F401

                message = str(error)[:300]
                self._notices.append({"event": "components.notice", "critical": True, "payload": {
                    "component_id": component_id, "message": f"操作未完成：{message}"}})
                if component.in_batch:
                    self._batch_result(component_id, "failed")
            elif snapshot is not None and service is component.service:
                self._apply_snapshot(component, service, snapshot)
                self._batch_observe(component)
        self._mark(component_id)

    def _apply_snapshot(self, component: _Component, service: Any, snapshot: Any) -> None:
        from subforge_app.components import OperationPhase

        if service is not component.service:
            # Belongs to an operation a newer check replaced: stop it instead of showing it.
            key = (id(service), snapshot.operation_id)
            if snapshot.phase not in {OperationPhase.COMPLETE, OperationPhase.FAILED, OperationPhase.CANCELLED} \
                    and service is not None and key not in self._stale_cancelled:
                self._stale_cancelled.add(key)
                self._spawn("stale-cancel", lambda: service.cancel(snapshot.operation_id))
            return
        if component.operation_id is None:
            component.operation_id = snapshot.operation_id
            component.presenter.expect_operation(snapshot.operation_id)
        if component.operation_id != snapshot.operation_id:
            return
        if not component.presenter.apply_snapshot(snapshot, expected_operation_id=component.operation_id):
            return
        if snapshot.phase in {OperationPhase.READY, OperationPhase.FAILED, OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT}:
            component.checked_at = self._wall_clock()  # a check ran to its end (not an install in progress)
        if snapshot.phase is OperationPhase.COMPLETE and snapshot.operation_id not in component.fallback_asked:
            component.fallback_asked.add(snapshot.operation_id)  # reused as "re-resolved once" marker
            if self._on_installed is not None:
                try:
                    self._on_installed(component.component_id)
                except Exception:
                    logger.exception("组件安装回调失败")
            self.resolve({"component_ids": [component.component_id]})
        elif snapshot.phase is OperationPhase.FAILED and snapshot.error:
            self._notices.append({"event": "components.notice", "critical": True, "payload": {
                "component_id": component.component_id, "message": f"{component.presenter.view_state.name}：{snapshot.error[:300]}"}})

    # ---- stop / close -----------------------------------------------------------------------
    def stop(self) -> bool:
        self._closed = True
        from subforge_app.components import OperationPhase

        self._batch = None  # nothing new starts; running checks are cancelled below
        cancel = self._opencode["cancel"]
        if self._opencode["busy"] and cancel is not None:
            cancel.set()
        for component in self._components.values():
            if component.versions_token is not None:
                component.versions_token.cancel()

        for component in self._components.values():
            service, operation_id = component.service, component.operation_id
            if service is None or operation_id is None or not component.running:
                continue
            try:
                phase = service.snapshot(operation_id).phase
                if phase not in {OperationPhase.COMPLETE, OperationPhase.FAILED, OperationPhase.CANCELLED,
                                 OperationPhase.CANCELLING, OperationPhase.READY}:
                    service.cancel(operation_id)
            except Exception:
                pass  # an install in its atomic commit cannot be cancelled: stop() waits for it
        return not any(t.is_alive() for t in self._threads)

    def close(self, timeout_seconds: float) -> None:
        self.stop()
        deadline = time.monotonic() + max(timeout_seconds, 0.5)
        for thread in list(self._threads):
            thread.join(max(0.0, deadline - time.monotonic()))
