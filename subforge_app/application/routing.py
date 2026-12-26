"""Domain registration point for the production application service.

Every business area (translation, speech, online video, submission, terms,
components ...) plugs into the WinUI bridge by registering one
:class:`DomainRegistration`. The host knows nothing about the areas; it only
sees the merged method table, tick events, bootstrap contributions and the
stop/save steps of the shared shutdown coordinator.

Rules a domain must follow (the registry enforces the checkable ones):

* every method name starts with one of the domain's declared ``prefixes``;
* methods that change anything (state, files, remote systems) are listed in
  ``side_effect_methods`` so the router demands an ``operation_id`` for them;
* ``tick`` runs on the host thread, returns *event intents* (dicts with
  ``event``, ``payload`` and optional ``task_id``/``run_id``/``document_id``/
  ``revision``/``critical``) and must never block;
* ``stop`` is polled by the shutdown coordinator and returns ``True`` only when
  every worker/process of the domain has really stopped;
* ``save`` persists whatever must survive a restart and raises on failure.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

Handler = Callable[[dict], dict]


@dataclass
class DomainRegistration:
    name: str
    prefixes: tuple[str, ...]
    methods: dict[str, Handler]
    side_effect_methods: frozenset[str] = frozenset()
    tick: Callable[[], list[dict[str, Any]]] | None = None
    bootstrap: Callable[[], dict[str, Any]] | None = None
    stop: Callable[[], bool] | None = None
    save: Callable[[], None] | None = None
    close: Callable[[float], None] | None = None
    #: ``True`` while the domain still runs background work the user must know about.
    busy: Callable[[], bool] | None = None
    #: Task kinds this domain owns: ``kind -> cancel(task) -> payload`` and
    #: ``kind -> describe(task) -> payload``. ``tasks.cancel`` / ``tasks.get`` route by kind.
    task_cancel: dict[str, Callable[[Any], dict]] = field(default_factory=dict)
    task_describe: dict[str, Callable[[Any], dict]] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)


class DomainRegistry:
    """Merged view over all registered domains."""

    def __init__(self) -> None:
        self._domains: dict[str, DomainRegistration] = {}
        self._methods: dict[str, Handler] = {}
        self._side_effects: set[str] = set()

    def register(self, domain: DomainRegistration) -> None:
        if not domain.name or domain.name in self._domains:
            raise ValueError(f"duplicate or empty domain name: {domain.name!r}")
        if not domain.prefixes:
            raise ValueError("a domain must declare at least one method prefix")
        for method, handler in domain.methods.items():
            if not any(method.startswith(prefix) for prefix in domain.prefixes):
                raise ValueError(f"{domain.name}: method {method!r} is outside its prefixes")
            if method in self._methods:
                raise ValueError(f"method {method!r} is already registered")
            if not callable(handler):
                raise ValueError(f"{domain.name}: handler for {method!r} is not callable")
        if not domain.side_effect_methods <= set(domain.methods):
            raise ValueError(f"{domain.name}: side-effect methods must be routed")
        self._domains[domain.name] = domain
        self._methods.update(domain.methods)
        self._side_effects.update(domain.side_effect_methods)

    @property
    def methods(self) -> dict[str, Handler]:
        return dict(self._methods)

    @property
    def side_effect_methods(self) -> frozenset[str]:
        return frozenset(self._side_effects)

    @property
    def domains(self) -> tuple[DomainRegistration, ...]:
        return tuple(self._domains.values())

    def get(self, name: str) -> DomainRegistration:
        return self._domains[name]

    def bootstrap(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for domain in self._domains.values():
            if domain.bootstrap is not None:
                result[domain.name] = domain.bootstrap()
        return result

    def tick(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for domain in self._domains.values():
            if domain.tick is not None:
                events.extend(domain.tick())
        return events

    def stop_all(self) -> bool:
        stopped = True
        for domain in self._domains.values():
            if domain.stop is not None and not domain.stop():
                stopped = False
        return stopped

    def save_all(self) -> None:
        errors: list[Exception] = []
        for domain in self._domains.values():
            if domain.save is None:
                continue
            try:
                domain.save()
            except Exception as error:  # keep saving the other domains
                errors.append(error)
        if errors:
            raise errors[0]

    def close_all(self, timeout_seconds: float) -> None:
        for domain in self._domains.values():
            if domain.close is not None:
                try:
                    domain.close(timeout_seconds)
                except Exception:
                    pass

    def busy_domains(self) -> list[str]:
        return [d.name for d in self._domains.values() if d.busy is not None and d.busy()]


def merge_prefixes(*groups: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(prefix for group in groups for prefix in group))
