"""Resolve local components without importing Qt or accessing the network."""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import quote

from subforge_app.local_data_paths import COMPONENTS_DIR, PROJECT_ROOT

from .catalog import COMPONENT_CATALOG
from .installer import ActivePointerError, read_active_package_info
from .models import (
    ComponentSpec,
    HealthState,
    InstalledPackageInfo,
    RequiredFile,
    ResolutionDiagnostic,
    ResolvedComponent,
    ResolutionSource,
)


class ComponentResolver:
    """Resolve components in deterministic priority order.

    Managed pointers live in ``active/<encoded-id>.json`` and contain a single
    package path relative to ``packages/<encoded-id>``::

        {"package": "2026.07.1"}
    """

    def __init__(
        self,
        *,
        app_root: str | Path | None = None,
        managed_root: str | Path | None = None,
        overrides: Mapping[str, str | Path] | None = None,
        catalog: Mapping[str, ComponentSpec] | None = None,
        legacy_candidates: Mapping[str, Sequence[str | Path]] | None = None,
        which: Callable[[str], str | None] | None = None,
        strict_overrides: bool = False,
    ) -> None:
        self.app_root = Path(app_root) if app_root is not None else PROJECT_ROOT
        self.managed_root = (
            Path(managed_root)
            if managed_root is not None
            else (
                COMPONENTS_DIR
                if app_root is None
                else self.app_root / "local_data" / "components"
            )
        )
        self.overrides = dict(overrides or {})
        self.catalog = catalog or COMPONENT_CATALOG
        self._legacy_candidates = {
            key: tuple(values) for key, values in (legacy_candidates or {}).items()
        }
        self._which = which or shutil.which
        self.strict_overrides = bool(strict_overrides)

    @staticmethod
    def _path_id(component_id: str) -> str:
        return quote(component_id, safe="-_.")

    def active_pointer_path(self, component: str | ComponentSpec) -> Path:
        component_id = (
            component.id if isinstance(component, ComponentSpec) else component
        )
        return self.managed_root / "active" / f"{self._path_id(component_id)}.json"

    def managed_package_root(self, component: str | ComponentSpec) -> Path:
        component_id = (
            component.id if isinstance(component, ComponentSpec) else component
        )
        return self.managed_root / "packages" / self._path_id(component_id)

    def resolve(
        self,
        component: str | ComponentSpec,
        *,
        explicit: str | Path | None = None,
    ) -> ResolvedComponent:
        spec = self.catalog[component] if isinstance(component, str) else component
        diagnostics: list[ResolutionDiagnostic] = []
        managed_diagnostics: list[ResolutionDiagnostic] = []
        managed_candidate, managed_package, managed_health = self._read_managed_pointer(
            spec, managed_diagnostics
        )
        managed_result: ResolvedComponent | None = None
        if managed_candidate is not None and managed_package is not None:
            managed_result = self._try_candidate(
                spec,
                ResolutionSource.MANAGED,
                managed_candidate,
                managed_diagnostics,
            )
            if managed_result is not None:
                managed_health = managed_result.health
        if managed_health is HealthState.INVALID and managed_result is None:
            managed_result = ResolvedComponent(
                spec=spec,
                source=ResolutionSource.MANAGED,
                health=HealthState.INVALID,
                root=managed_candidate,
            )

        first_invalid: ResolvedComponent | None = None
        ordered_candidates: list[tuple[ResolutionSource, Path]] = []
        if explicit is not None and str(explicit).strip():
            ordered_candidates.append(
                (ResolutionSource.EXPLICIT, Path(explicit).expanduser())
            )

        override = self.overrides.get(spec.id)
        if override is not None and str(override).strip():
            ordered_candidates.append(
                (ResolutionSource.USER_OVERRIDE, Path(override).expanduser())
            )

        for source, candidate in ordered_candidates:
            resolved = self._try_candidate(spec, source, candidate, diagnostics)
            if resolved is None:
                if self.strict_overrides:
                    return self._with_managed_state(
                        ResolvedComponent(
                            spec=spec,
                            source=source,
                            health=HealthState.INVALID,
                            root=candidate.resolve(strict=False),
                            diagnostics=tuple(diagnostics),
                        ),
                        diagnostics=diagnostics,
                        managed_health=managed_health,
                        managed_package=managed_package,
                    )
                continue
            if resolved.available:
                return self._with_managed_state(
                    resolved,
                    diagnostics=(*diagnostics, *managed_diagnostics),
                    managed_health=managed_health,
                    managed_package=managed_package,
                )
            if self.strict_overrides:
                return self._with_managed_state(
                    resolved,
                    diagnostics=diagnostics,
                    managed_health=managed_health,
                    managed_package=managed_package,
                )
            if first_invalid is None:
                first_invalid = resolved

        diagnostics.extend(managed_diagnostics)
        if managed_result is not None:
            if managed_result.available:
                return self._with_managed_state(
                    managed_result,
                    diagnostics=diagnostics,
                    managed_health=managed_health,
                    managed_package=managed_package,
                )
            if first_invalid is None:
                first_invalid = managed_result

        legacy_values = self._legacy_candidates.get(spec.id, spec.legacy_candidates)
        for value in legacy_values:
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = self.app_root / candidate
            resolved = self._try_candidate(
                spec, ResolutionSource.LEGACY, candidate, diagnostics
            )
            if resolved is None:
                continue
            if resolved.available:
                return self._with_managed_state(
                    resolved,
                    diagnostics=diagnostics,
                    managed_health=managed_health,
                    managed_package=managed_package,
                )
            if first_invalid is None:
                first_invalid = resolved

        for command in spec.path_names:
            found = self._which(command)
            if not found:
                continue
            resolved = self._try_candidate(
                spec, ResolutionSource.PATH, Path(found), diagnostics
            )
            if resolved is None:
                continue
            if resolved.available:
                return self._with_managed_state(
                    resolved,
                    diagnostics=diagnostics,
                    managed_health=managed_health,
                    managed_package=managed_package,
                )
            if first_invalid is None:
                first_invalid = resolved

        if first_invalid is not None:
            diagnostics.append(
                ResolutionDiagnostic(
                    code="component_invalid",
                    message=f"No valid installation found for {spec.display_name}",
                    source=first_invalid.source,
                    candidate=first_invalid.root,
                )
            )
            return self._with_managed_state(
                first_invalid,
                diagnostics=diagnostics,
                managed_health=managed_health,
                managed_package=managed_package,
            )

        diagnostics.append(
            ResolutionDiagnostic(
                code="component_missing",
                message=f"No valid installation found for {spec.display_name}",
                source=ResolutionSource.MISSING,
            )
        )
        return ResolvedComponent(
            spec=spec,
            source=ResolutionSource.MISSING,
            health=HealthState.MISSING,
            diagnostics=tuple(diagnostics),
            managed_health=managed_health,
            managed_package=managed_package,
        )

    @staticmethod
    def _with_managed_state(
        resolved: ResolvedComponent,
        *,
        diagnostics: Sequence[ResolutionDiagnostic],
        managed_health: HealthState,
        managed_package: InstalledPackageInfo | None,
    ) -> ResolvedComponent:
        reported_version = (
            managed_package.version
            if resolved.source is ResolutionSource.MANAGED
            and managed_package is not None
            else None
        )
        return replace(
            resolved,
            diagnostics=tuple(diagnostics),
            managed_health=managed_health,
            managed_package=managed_package,
            reported_version=reported_version,
        )

    def _read_managed_pointer(
        self,
        spec: ComponentSpec,
        diagnostics: list[ResolutionDiagnostic],
    ) -> tuple[Path | None, InstalledPackageInfo | None, HealthState]:
        pointer = self.active_pointer_path(spec)
        if not pointer.exists():
            return None, None, HealthState.MISSING
        try:
            data: Any = json.loads(pointer.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            diagnostics.append(
                ResolutionDiagnostic(
                    code="managed_pointer_invalid_json",
                    message=f"Managed active pointer could not be read: {error}",
                    source=ResolutionSource.MANAGED,
                    candidate=pointer,
                )
            )
            return None, None, HealthState.INVALID

        package = data.get("package") if isinstance(data, dict) else None
        if not isinstance(package, str) or not package.strip():
            diagnostics.append(
                ResolutionDiagnostic(
                    code="managed_pointer_invalid",
                    message="Managed active pointer must contain a non-empty package string",
                    source=ResolutionSource.MANAGED,
                    candidate=pointer,
                )
            )
            return None, None, HealthState.INVALID

        relative = PurePath(package)
        if relative.is_absolute() or ".." in relative.parts:
            self._append_pointer_escape(pointer, diagnostics)
            return None, None, HealthState.INVALID

        package_root = self.managed_package_root(spec).resolve(strict=False)
        candidate = (package_root / Path(package)).resolve(strict=False)
        if not self._is_within(candidate, package_root):
            self._append_pointer_escape(pointer, diagnostics)
            return candidate, None, HealthState.INVALID
        try:
            validated = read_active_package_info(
                spec.id,
                packages_dir=self.managed_root / "packages",
                active_dir=self.managed_root / "active",
                repair=False,
            )
        except ActivePointerError as error:
            diagnostics.append(
                ResolutionDiagnostic(
                    code="managed_receipt_invalid",
                    message=f"Managed package receipt or contents are invalid: {error}",
                    source=ResolutionSource.MANAGED,
                    candidate=candidate,
                )
            )
            return candidate, None, HealthState.INVALID
        if validated is None or validated.package_root.resolve() != candidate:
            diagnostics.append(
                ResolutionDiagnostic(
                    code="managed_package_invalid",
                    message="Managed active package could not be validated",
                    source=ResolutionSource.MANAGED,
                    candidate=candidate,
                )
            )
            return candidate, None, HealthState.INVALID
        return validated.package_root, validated, HealthState.AVAILABLE

    @staticmethod
    def _is_within(path: Path, parent: Path) -> bool:
        try:
            return os.path.commonpath(
                (os.path.normcase(path), os.path.normcase(parent))
            ) == os.path.normcase(parent)
        except ValueError:
            return False

    @staticmethod
    def _append_pointer_escape(
        pointer: Path, diagnostics: list[ResolutionDiagnostic]
    ) -> None:
        diagnostics.append(
            ResolutionDiagnostic(
                code="managed_pointer_escape",
                message="Managed package path escapes its component package root",
                source=ResolutionSource.MANAGED,
                candidate=pointer,
            )
        )

    def _try_candidate(
        self,
        spec: ComponentSpec,
        source: ResolutionSource,
        candidate: Path,
        diagnostics: list[ResolutionDiagnostic],
    ) -> ResolvedComponent | None:
        root = self._candidate_root(candidate, spec.required_files[0])
        if root is None:
            diagnostics.append(
                ResolutionDiagnostic(
                    code="candidate_not_found",
                    message=f"Candidate does not exist: {candidate}",
                    source=source,
                    candidate=candidate,
                )
            )
            try:
                exists = candidate.exists()
            except OSError:
                exists = False
            if not exists:
                return None
            return ResolvedComponent(
                spec=spec,
                source=source,
                health=HealthState.INVALID,
                root=candidate.resolve(strict=False),
                diagnostics=tuple(diagnostics),
            )

        files: list[Path] = []
        missing: list[str] = []
        for required in spec.required_files:
            paths = self._find_required_files(root, required)
            if not paths:
                missing.append(required.relative_path)
            else:
                files.extend(path.resolve() for path in paths)
        if missing:
            diagnostics.append(
                ResolutionDiagnostic(
                    code="candidate_missing_files",
                    message=f"Candidate is missing required files: {', '.join(missing)}",
                    source=source,
                    candidate=candidate,
                )
            )
            return ResolvedComponent(
                spec=spec,
                source=source,
                health=HealthState.INVALID,
                root=root.resolve(),
                diagnostics=tuple(diagnostics),
            )

        return ResolvedComponent(
            spec=spec,
            source=source,
            health=HealthState.AVAILABLE,
            root=root.resolve(),
            files=tuple(files),
            diagnostics=tuple(diagnostics),
        )

    @staticmethod
    def _candidate_root(candidate: Path, primary: RequiredFile) -> Path | None:
        try:
            if candidate.is_dir():
                return candidate
            if not candidate.is_file():
                return None
        except OSError:
            return None
        pattern = PurePath(primary.relative_path).name.casefold()
        if fnmatch.fnmatchcase(candidate.name.casefold(), pattern):
            parent_count = len(PurePath(primary.relative_path).parts) - 1
            root = candidate.parent
            for _ in range(parent_count):
                root = root.parent
            return root
        return None

    @classmethod
    def _find_required_file(cls, root: Path, required: RequiredFile) -> Path | None:
        """Locate one required file under *root*, canonical location first."""

        files = cls._find_required_files(root, required)
        return files[0] if files else None

    @classmethod
    def _find_required_files(
        cls, root: Path, required: RequiredFile
    ) -> tuple[Path, ...]:
        """Locate the first valid canonical or alternate required-file set."""

        for relative in required.search_paths:
            found = cls._find_relative_files(root, relative)
            if found:
                return found if required.allow_multiple else found[:1]
        return ()

    @staticmethod
    def _find_relative_file(root: Path, relative_path: str) -> Path | None:
        files = ComponentResolver._find_relative_files(root, relative_path)
        return files[0] if files else None

    @staticmethod
    def _find_relative_files(root: Path, relative_path: str) -> tuple[Path, ...]:
        current = root
        parts = PurePath(relative_path).parts
        for index, part in enumerate(parts):
            try:
                entries = tuple(current.iterdir())
            except (OSError, NotADirectoryError):
                return ()
            is_filename = index == len(parts) - 1
            pattern = part.casefold()
            matches = [
                entry
                for entry in entries
                if (
                    fnmatch.fnmatchcase(entry.name.casefold(), pattern)
                    if is_filename
                    else entry.name.casefold() == pattern
                )
            ]
            if not matches:
                return ()
            ordered = sorted(matches, key=lambda item: item.name.casefold())
            if is_filename:
                files = []
                for match in ordered:
                    try:
                        if match.is_file():
                            files.append(match)
                    except OSError:
                        continue
                return tuple(files)
            current = ordered[0]
        try:
            return (current,) if current.is_file() else ()
        except OSError:
            return ()


def resolve_component(
    component: str | ComponentSpec,
    *,
    explicit: str | Path | None = None,
    app_root: str | Path | None = None,
    managed_root: str | Path | None = None,
    overrides: Mapping[str, str | Path] | None = None,
) -> ResolvedComponent:
    """Convenience wrapper for one-off component resolution."""

    return ComponentResolver(
        app_root=app_root,
        managed_root=managed_root,
        overrides=overrides,
    ).resolve(component, explicit=explicit)


def configured_component_resolver(
    *,
    app_root: str | Path | None = None,
    managed_root: str | Path | None = None,
    overrides: Mapping[str, str | Path] | None = None,
    catalog: Mapping[str, ComponentSpec] | None = None,
    legacy_candidates: Mapping[str, Sequence[str | Path]] | None = None,
    which: Callable[[str], str | None] | None = None,
    strict_overrides: bool = True,
) -> ComponentResolver:
    """Build a resolver with persisted global overrides for the real app only.

    A resolver is deliberately dependency-free by default: installers, tests and
    migrations must be able to inspect an arbitrary store without opening the
    desktop QSettings database.  Product call sites that resolve a component for
    execution use this adapter instead.  Test/custom application roots never
    inherit a developer's local override.
    """

    effective_overrides: dict[str, str | Path] = {}
    selected_root = Path(app_root) if app_root is not None else PROJECT_ROOT
    try:
        is_current_app = selected_root.resolve() == PROJECT_ROOT.resolve()
    except OSError:
        is_current_app = selected_root == PROJECT_ROOT
    if is_current_app:
        try:
            # Keep this import lazy.  user_settings imports Whisper defaults,
            # which in turn imports component resolution helpers.
            from subforge_app.user_settings import UserSettingsStore

            saved = UserSettingsStore().load().get("component_overrides", {})
            if isinstance(saved, Mapping):
                effective_overrides.update(
                    {
                        key: value
                        for key, value in saved.items()
                        if isinstance(key, str)
                        and isinstance(value, str)
                        and key.strip()
                        and value.strip()
                    }
                )
        except (OSError, RuntimeError, ValueError):
            # Resolution still has managed / legacy / PATH fallbacks if settings
            # are temporarily unreadable during early startup.
            pass
    if overrides:
        effective_overrides.update(overrides)
    return ComponentResolver(
        app_root=app_root,
        managed_root=managed_root,
        overrides=effective_overrides,
        catalog=catalog,
        legacy_candidates=legacy_candidates,
        which=which,
        strict_overrides=strict_overrides,
    )
