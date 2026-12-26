"""Production application composition for ``main.py --frontend winui``.

Compared with :class:`service.SyntheticApplicationService` this one is backed by the
user's real data: complete settings through ``UserSettingsStore``, the API
configuration file, real SRT documents and the product's translation worker. It never
imports Widgets and never builds a window.

Speech and online video (stage 2) are registered here by default (``speech_domain``/``online_domain``,
with ``speech_options``/``online_options`` for injected test doubles). Extending it further (submission,
terms, components): write a factory
``def make_domain(service) -> DomainRegistration`` and pass it in ``extra_domains`` (or
call ``service.add_domain``). See :mod:`routing` for the contract and
``docs/winui-migration-implementation-20261025.md`` for the checklist.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from typing import Any

from subforge_app.frontend_bridge.protocol import ProtocolError

from .api_config import ApiConfigService
from .decisions import DecisionRegistry
from .handoff import SpeechHandoff, SubmissionHandoff, TranslationHandoff
from .routing import DomainRegistration, DomainRegistry
from .settings import ProductionSettingsService, SettingsStore
from .shutdown import ShutdownCoordinator
from .tasks import TERMINAL_STATES, TaskRegistry
from .translation_config import build_post_process
from .translation_domain import TranslationDomain, default_terms_loader
from .workspace import DocumentWorkspace, WorkspaceStore

logger = logging.getLogger(__name__)

DomainFactory = Callable[["ProductionApplicationService"], DomainRegistration]


def _discover_video(subtitle_path: str):
    """Local, strict subtitle -> video discovery (the Qt link controller's own function)."""
    from subforge_app.subtitle_video_link import discover_subtitle_video

    return discover_subtitle_video(subtitle_path)


class ProductionApplicationService:
    """Same host-facing surface as the synthetic service: ``methods``, ``tick``, ``disconnect``."""

    synthetic = False
    _CORE_SIDE_EFFECTS = frozenset({
        "settings.update", "api.update", "tasks.cancel", "decisions.respond",
        "app.request_close", "app.close_action",
    })
    _ALWAYS_ALLOWED = frozenset({"app.request_close", "app.close_action", "tasks.cancel"})

    def __init__(
        self,
        *,
        settings_store: SettingsStore | None = None,
        api_config_path: str | None = None,
        workspace_store: WorkspaceStore | None = None,
        runner_factory: Callable[..., Any] | None = None,
        terms_loader: Callable[[str], tuple[Any, Any]] | None = None,
        extra_domains: Iterable[DomainFactory] = (),
        speech_options: dict[str, Any] | None = None,
        online_options: dict[str, Any] | None = None,
        submission_options: dict[str, Any] | None = None,
        terms_options: dict[str, Any] | None = None,
        components_options: dict[str, Any] | None = None,
        api_tools_options: dict[str, Any] | None = None,
        window_options: dict[str, Any] | None = None,
        persist_submission_session: bool | None = None,
        translation_options: dict[str, Any] | None = None,
        subtitle_check_options: dict[str, Any] | None = None,
    ) -> None:
        # The WinUI-private submission session (P01) is written only when this is the real host (no injected
        # settings store); tests that inject doubles stay in memory unless they pass a session store.
        if persist_submission_session is None:
            persist_submission_session = settings_store is None
        if settings_store is None:
            from subforge_app.user_settings import UserSettingsStore

            settings_store = UserSettingsStore()
        self.settings = ProductionSettingsService(settings_store)
        self.api = ApiConfigService(api_config_path)
        self.tasks = TaskRegistry(capacity=5000)
        self.decisions = DecisionRegistry()
        self.registry = DomainRegistry()
        self._auto_api_check = False
        self.shutdown = ShutdownCoordinator(stop=self._stop_all, save=self._save_all)
        self._task_cancel: dict[str, Callable[[Any], dict]] = {}
        self._task_describe: dict[str, Callable[[Any], dict]] = {}
        self.workspace = DocumentWorkspace(post_process=build_post_process(self.settings.values()))
        translation_kwargs: dict[str, Any] = {
            "video_matcher": _discover_video, "translated_title_for": self._translated_title_for,
            "on_exported": self._subtitle_exported, "on_relocated": self._media_relocated,
        }
        if runner_factory is not None:
            translation_kwargs["runner_factory"] = runner_factory
        translation_kwargs.update(translation_options or {})
        self.translation = TranslationDomain(
            workspace=self.workspace,
            settings_values=self.settings.values,
            api_config=self.api.current,
            tasks=self.tasks,
            decisions=self.decisions,
            accepts_tasks=lambda: self.shutdown.view()["accepts_tasks"],
            terms_loader=terms_loader or default_terms_loader,
            store=workspace_store if workspace_store is not None else WorkspaceStore(),
            **translation_kwargs,
        )
        self.add_domain(self.translation.registration())
        accepts = lambda: self.shutdown.view()["accepts_tasks"]  # noqa: E731
        translation_handoff = TranslationHandoff(lambda: self.translation)
        # Speech and online video (stage 2). Both talk to the translation workspace and to each
        # other only through in-host hand-offs, never through the front end's pages.
        from .online_domain import OnlineDomain
        from .speech_domain import SpeechDomain

        self.speech = SpeechDomain(settings=self.settings, accepts_tasks=accepts,
                                   translation_handoff=translation_handoff, **(speech_options or {}))
        self.add_domain(self.speech.registration())
        self.online = OnlineDomain(settings=self.settings, accepts_tasks=accepts,
                                   translation_handoff=translation_handoff,
                                   speech_handoff=SpeechHandoff(lambda: self.speech),
                                   submission_handoff=SubmissionHandoff(lambda: self.submission),
                                   **(online_options or {}))
        self.add_domain(self.online.registration())
        # Stage 3: video submission, terms, components and the API check/model-list tools.
        from .api_tools_domain import ApiToolsDomain
        from .components_domain import ComponentsDomain
        from .submission_domain import SubmissionDomain
        from .terms_domain import TermsDomain

        from .submission_session import SubmissionSessionStore

        submission_kwargs: dict[str, Any] = {}
        if persist_submission_session:
            submission_kwargs["session_store"] = SubmissionSessionStore()
        submission_kwargs.update(submission_options or {})
        self.submission = SubmissionDomain(settings=self.settings, api_config=self.api.current,
                                           terms_loader=terms_loader or default_terms_loader,
                                           decisions=self.decisions, accepts_tasks=accepts,
                                           **submission_kwargs)
        self.add_domain(self.submission.registration())
        self.terms = TermsDomain(settings=self.settings, decisions=self.decisions,
                                 translation_busy=lambda: "translation" in self.registry.busy_domains(),
                                 **(terms_options or {}))
        self.add_domain(self.terms.registration())
        component_options = {"on_installed": self._component_installed, **(components_options or {})}
        self.components = ComponentsDomain(decisions=self.decisions, accepts_tasks=accepts, settings=self.settings,
                                           **component_options)
        self.add_domain(self.components.registration())
        self.api_tools = ApiToolsDomain(api_config=self.api.current, **(api_tools_options or {}))
        self.add_domain(self.api_tools.registration())
        from .window_domain import WindowDomain

        self.window = WindowDomain(**(window_options or {}))
        self.add_domain(self.window.registration())
        from .subtitle_check_domain import SubtitleCheckDomain

        self.subtitle_check = SubtitleCheckDomain(
            workspace=self.workspace, settings_values=self.settings.values,
            terms_loader=terms_loader or default_terms_loader,
            terms_call=lambda method, payload: self._handlers[method](payload),
            **(subtitle_check_options or {}))
        self.add_domain(self.subtitle_check.registration())
        for factory in extra_domains:
            self.add_domain(factory(self))
        self._core = {
            "app.bootstrap": self.bootstrap,
            "app.activate": lambda payload: {"activated": True, "synthetic": False},
            "app.request_close": self.shutdown.request,
            "app.close_action": self.shutdown.action,
            "settings.get": self.settings.get,
            "settings.update": self._settings_update,
            "api.get": self.api.get,
            "api.update": self._api_update,
            "app.busy": lambda payload: {"busy": self.registry.busy_domains()},
            "tasks.get": self._get_tasks,
            "tasks.cancel": self._cancel_task,
            "decisions.respond": self.decisions.respond,
        }
        self.side_effect_methods = frozenset(self._CORE_SIDE_EFFECTS | self.registry.side_effect_methods)
        self._handlers = {**self.registry.methods, **self._core}
        # Saved terms change the processed text of open documents (T16), like the Qt window's refresh.
        for name in [item for item in self._handlers if item.startswith("terms.") and item in self.registry.side_effect_methods]:
            self._handlers[name] = self._refresh_after_terms(self._handlers[name])
        self.methods = {method: (lambda payload, method=method: self.dispatch(method, payload))
                        for method in self._handlers}

    # ---- composition ----------------------------------------------------------------------
    def add_domain(self, domain: DomainRegistration) -> None:
        """Register a business domain. Must be called before the host starts routing."""
        self.registry.register(domain)
        self._task_cancel.update(domain.task_cancel)
        self._task_describe.update(domain.task_describe)

    def _component_installed(self, component_id: str) -> None:
        """A newly installed tool must reach the domains that resolved it at start-up (like the Qt page)."""
        if component_id in {"yt-dlp", "ffmpeg", "deno", "pot-provider"}:
            self.online._rebuild_when_idle()
        if component_id == "ffmpeg":
            self.submission.refresh_tools()

    def _settings_update(self, payload: dict) -> dict:
        """Save settings, then refresh the open documents' derived text when a rule/typesetting key changed (T16)."""
        changes = payload.get("changes")
        result = self.settings.update(payload)
        if isinstance(changes, dict):
            try:
                self.translation.settings_changed(set(changes))
            except Exception:
                logger.exception("设置保存后刷新文档失败")
        return result

    def _refresh_after_terms(self, handler: Callable[[dict], dict]) -> Callable[[dict], dict]:
        def wrapped(payload: dict) -> dict:
            result = handler(payload)
            if isinstance(result, dict) and result.get("status") not in {"needs_decision", "cancelled"}:
                try:
                    self.translation.terms_changed()
                except Exception:
                    logger.exception("术语保存后刷新文档失败")
            return result

        return wrapped

    def _translated_title_for(self, video_path: str) -> str:
        """The submission's translated title of a video (the Qt 'use submission title for export names')."""
        key = os.path.normcase(os.path.abspath(video_path))
        for entry in getattr(self.submission, "_entries", {}).values():
            if entry.video_path and os.path.normcase(os.path.abspath(entry.video_path)) == key:
                return str(entry.source.get("translated_title", "") or "")
        return ""

    def _media_relocated(self, moved: dict[str, str]) -> None:
        """A package export moved media or subtitles: keep submission entries pointing at the new files."""
        self.submission.relocate_media(moved)

    def _subtitle_exported(self, video_path: str, subtitle_path: str, source_path: str = "") -> None:
        """Hand both exact subtitle paths to the linked video's submission entry (T15)."""
        self.submission.subtitle_exported(video_path, subtitle_path, source_path=source_path)

    def _api_update(self, payload: dict) -> dict:
        """Save the API configuration, then run the opt-out automatic connection check (A04)."""
        result = self.api.update(payload)
        if self._auto_api_check:
            try:
                self.api_tools.auto_check()
            except Exception:
                logger.exception("API 自动检查未能启动")
        return result

    def start_background_checks(self) -> None:
        """Start-up extras kept out of ``restore_state`` so tests never reach the network by accident.

        Only the real host calls this; it also arms the automatic check after saved API changes.
        """
        self._auto_api_check = True
        try:
            self.api_tools.auto_check()
        except Exception:
            logger.exception("API 自动检查未能启动")
        try:
            self.components.start_auto_check()
        except Exception:
            logger.exception("组件自动检查未能安排")

    def restore_state(self) -> None:
        """The last start-up step: reload the persisted workspace (after maintenance)."""
        self.translation.restore()
        self.online.restore()
        self.submission.restore()

    # ---- host surface ---------------------------------------------------------------------
    def dispatch(self, method: str, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ProtocolError("invalid_argument", "命令参数必须是对象。")
        handler = self._handlers.get(method) if isinstance(method, str) else None
        if handler is None:
            raise ProtocolError("method_not_found", "宿主不支持该命令。")
        if (self.shutdown.phase != "running" and method in self.side_effect_methods
                and method not in self._ALWAYS_ALLOWED):
            raise ProtocolError("app_closing", "程序正在关闭，请等待或返回程序。")
        return handler(payload)

    def tick(self) -> list[dict[str, Any]]:
        events = self.registry.tick()
        previous = self.shutdown.phase
        state = self.shutdown.poll()
        if state["phase"] != previous:
            events.append({"event": "app.shutdown", "payload": state})
        return events

    def disconnect(self) -> None:
        """Connection lost: stop domain work immediately (idempotent)."""
        self.shutdown.request()

    def close(self, timeout_seconds: float = 8.0) -> None:
        """Final cleanup in the host process: stop, wait for workers, best-effort save."""
        self.shutdown.request()
        self.registry.close_all(timeout_seconds)
        for _ in range(3):
            self.registry.tick()
            if self.shutdown.poll()["phase"] in {"ready", "save_failed"}:
                break

    # ---- core commands --------------------------------------------------------------------
    def bootstrap(self, payload: dict) -> dict:
        domains = self.registry.bootstrap()
        translation = domains.get("translation", {})
        return {
            "synthetic": False,
            "capabilities": sorted(self.methods),
            "documents": translation.get("documents", []),
            "active_document_id": translation.get("active_document_id"),
            "restore_notes": translation.get("restore_notes", []),
            "settings": self.settings.get({}),
            "api": self.api.get(),
            "tasks": [self._describe(task) for task in self.tasks.all()
                      if task.state not in TERMINAL_STATES],
            "domains": domains,
            "shutdown": self.shutdown.view(),
        }

    def _describe(self, task) -> dict:
        describe = self._task_describe.get(task.kind)
        return describe(task) if describe is not None else task.view()

    def _get_tasks(self, payload: dict) -> dict:
        if "task_id" in payload:
            return self._describe(self.tasks.get(payload.get("task_id"), payload.get("run_id")))
        return {"tasks": [self._describe(task) for task in self.tasks.all()]}

    def _cancel_task(self, payload: dict) -> dict:
        task = self.tasks.get(payload.get("task_id"), payload.get("run_id"))
        cancel = self._task_cancel.get(task.kind)
        if cancel is not None:
            return cancel(task)
        return self.tasks.cancel(task.task_id, task.run_id).view()

    # ---- shutdown steps -------------------------------------------------------------------
    def _stop_all(self) -> bool:
        return self.registry.stop_all()

    def _save_all(self) -> None:
        self.registry.save_all()
