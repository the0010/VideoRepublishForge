"""Pure component update assessment based on trusted package identities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .models import (
    ComponentCandidate,
    HealthState,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
    candidate_package_identity,
    freeze_package_identity,
)


class UpdateDisposition(str, Enum):
    UNKNOWN = "unknown"
    MISSING = "missing"
    REPAIR_NEEDED = "repair_needed"
    UP_TO_DATE = "up_to_date"
    UPDATE_AVAILABLE = "update_available"
    EXTERNAL_AVAILABLE = "external_available"
    COMPARISON_UNAVAILABLE = "comparison_unavailable"


@dataclass(frozen=True, slots=True)
class ComponentUpdateAssessment:
    component_id: str
    disposition: UpdateDisposition
    resolved: ResolvedComponent
    candidate: ComponentCandidate | None
    installed_version: str | None
    available_version: str | None
    installed_identity: Mapping[str, Any] | None
    candidate_identity: Mapping[str, Any] | None
    total_download_size: int
    source_kind: SourceKind | None
    current_is_external: bool
    managed_shadowed: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "installed_identity", freeze_package_identity(self.installed_identity)
        )
        object.__setattr__(
            self, "candidate_identity", freeze_package_identity(self.candidate_identity)
        )

    @property
    def resolution(self) -> ResolvedComponent:
        return self.resolved

    @property
    def current_version(self) -> str | None:
        return self.installed_version

    @property
    def candidate_version(self) -> str | None:
        return self.available_version

    @property
    def candidate_source(self) -> SourceKind | None:
        return self.source_kind

    @property
    def candidate_size(self) -> int:
        return self.total_download_size


_EXTERNAL_SOURCES = frozenset(
    {
        ResolutionSource.EXPLICIT,
        ResolutionSource.USER_OVERRIDE,
        ResolutionSource.LEGACY,
        ResolutionSource.PATH,
    }
)


def assess_component_update(
    resolution: ResolvedComponent,
    candidate: ComponentCandidate | None,
) -> ComponentUpdateAssessment:
    """Compare a candidate only with a validated managed receipt identity.

    Version strings are display facts only. They are never ordered or used to infer
    whether a candidate is newer than an installed package.
    """

    managed = resolution.managed_package
    current_is_external = (
        resolution.health is HealthState.AVAILABLE
        and resolution.source in _EXTERNAL_SOURCES
    )
    managed_shadowed = (
        current_is_external
        and resolution.managed_health is HealthState.AVAILABLE
        and managed is not None
    )
    installed_identity = managed.package_identity if managed is not None else None
    candidate_identity = (
        candidate_package_identity(candidate) if candidate is not None else None
    )

    if candidate is None:
        disposition = UpdateDisposition.UNKNOWN
    elif resolution.managed_health is HealthState.INVALID:
        disposition = UpdateDisposition.REPAIR_NEEDED
    elif managed is not None and resolution.managed_health is HealthState.AVAILABLE:
        if installed_identity is None:
            disposition = UpdateDisposition.COMPARISON_UNAVAILABLE
        elif installed_identity == candidate_identity:
            disposition = UpdateDisposition.UP_TO_DATE
        else:
            disposition = UpdateDisposition.UPDATE_AVAILABLE
    elif (
        resolution.source is ResolutionSource.MANAGED
        and resolution.health is HealthState.AVAILABLE
    ):
        disposition = UpdateDisposition.COMPARISON_UNAVAILABLE
    elif current_is_external:
        disposition = UpdateDisposition.EXTERNAL_AVAILABLE
    elif resolution.health is HealthState.INVALID:
        disposition = UpdateDisposition.REPAIR_NEEDED
    else:
        disposition = UpdateDisposition.MISSING

    return ComponentUpdateAssessment(
        component_id=resolution.component_id,
        disposition=disposition,
        resolved=resolution,
        candidate=candidate,
        installed_version=(
            managed.version if managed is not None else resolution.reported_version
        ),
        available_version=candidate.version if candidate is not None else None,
        installed_identity=installed_identity,
        candidate_identity=candidate_identity,
        total_download_size=(
            sum(artifact.size for artifact in candidate.artifacts)
            if candidate is not None
            else 0
        ),
        source_kind=candidate.source_kind if candidate is not None else None,
        current_is_external=current_is_external,
        managed_shadowed=managed_shadowed,
    )
