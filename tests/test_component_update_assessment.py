from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from subforge_app.components import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentKind,
    ComponentSpec,
    ComponentUpdateAssessment,
    HealthState,
    InstalledFileInfo,
    InstalledPackageInfo,
    InstalledPackageOrigin,
    RequiredFile,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
    UpdateDisposition,
    assess_component_update,
    candidate_package_identity,
)


SPEC = ComponentSpec(
    id="engine",
    display_name="Engine",
    kind=ComponentKind.EXECUTABLE,
    required_files=(RequiredFile("engine.exe", executable=True),),
)


def _candidate(
    digest: str = "a" * 64,
    *,
    version: str = "candidate-v1",
    source: SourceKind = SourceKind.OFFICIAL,
) -> ComponentCandidate:
    return ComponentCandidate(
        component_id="engine",
        version=version,
        artifacts=(
            ArtifactCandidate(
                url="https://downloads.example/engine.exe",
                filename="engine.exe",
                sha256=digest,
                size=12,
                source_type="direct",
            ),
        ),
        source_kind=source,
    )


def _package(
    identity,
    *,
    version: str = "installed-v1",
) -> InstalledPackageInfo:
    return InstalledPackageInfo(
        component_id="engine",
        version=version,
        package_identity=identity,
        source_kind=InstalledPackageOrigin.OFFICIAL,
        installed_at="2026-08-26T00:00:00+00:00",
        package_root=Path("packages/engine/installed-v1"),
        files=(InstalledFileInfo("engine.exe", 12, "f" * 64),),
    )


def _resolution(
    *,
    source: ResolutionSource,
    health: HealthState,
    managed_health: HealthState = HealthState.MISSING,
    managed_package: InstalledPackageInfo | None = None,
) -> ResolvedComponent:
    return ResolvedComponent(
        spec=SPEC,
        source=source,
        health=health,
        root=Path("current") if health is not HealthState.MISSING else None,
        files=(Path("current/engine.exe"),)
        if health is HealthState.AVAILABLE
        else (),
        managed_health=managed_health,
        managed_package=managed_package,
        reported_version=(
            managed_package.version
            if source is ResolutionSource.MANAGED and managed_package is not None
            else None
        ),
    )


@pytest.mark.parametrize(
    ("resolution", "candidate", "expected"),
    [
        pytest.param(
            _resolution(
                source=ResolutionSource.MISSING, health=HealthState.MISSING
            ),
            None,
            UpdateDisposition.UNKNOWN,
            id="unknown-without-candidate",
        ),
        pytest.param(
            _resolution(
                source=ResolutionSource.MISSING, health=HealthState.MISSING
            ),
            _candidate(),
            UpdateDisposition.MISSING,
            id="missing",
        ),
        pytest.param(
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.INVALID,
                managed_health=HealthState.INVALID,
            ),
            _candidate(),
            UpdateDisposition.REPAIR_NEEDED,
            id="repair-needed",
        ),
        pytest.param(
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                managed_health=HealthState.AVAILABLE,
                managed_package=_package(candidate_package_identity(_candidate())),
            ),
            _candidate(),
            UpdateDisposition.UP_TO_DATE,
            id="up-to-date",
        ),
        pytest.param(
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                managed_health=HealthState.AVAILABLE,
                managed_package=_package(candidate_package_identity(_candidate("b" * 64))),
            ),
            _candidate(),
            UpdateDisposition.UPDATE_AVAILABLE,
            id="update-available",
        ),
        pytest.param(
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                managed_health=HealthState.AVAILABLE,
                managed_package=_package(None),
            ),
            _candidate(),
            UpdateDisposition.COMPARISON_UNAVAILABLE,
            id="comparison-unavailable",
        ),
        pytest.param(
            _resolution(
                source=ResolutionSource.PATH, health=HealthState.AVAILABLE
            ),
            _candidate(),
            UpdateDisposition.EXTERNAL_AVAILABLE,
            id="external-available",
        ),
    ],
)
def test_assess_component_update_covers_every_disposition(
    resolution, candidate, expected
):
    assessment = assess_component_update(resolution, candidate)

    assert assessment.disposition is expected
    assert assessment.component_id == "engine"


def test_managed_identity_remains_authoritative_when_external_source_shadows_it():
    candidate = _candidate(version="candidate-display-version")
    managed = _package(
        candidate_package_identity(candidate), version="installed-display-version"
    )
    resolution = _resolution(
        source=ResolutionSource.EXPLICIT,
        health=HealthState.AVAILABLE,
        managed_health=HealthState.AVAILABLE,
        managed_package=managed,
    )

    assessment = assess_component_update(resolution, candidate)

    assert assessment.disposition is UpdateDisposition.UP_TO_DATE
    assert assessment.current_is_external is True
    assert assessment.managed_shadowed is True
    assert assessment.installed_version == "installed-display-version"
    assert assessment.available_version == "candidate-display-version"
    assert assessment.total_download_size == 12
    assert assessment.source_kind is SourceKind.OFFICIAL


def test_identity_not_version_order_determines_the_update_disposition():
    candidate = _candidate("a" * 64, version="1")
    different = _package(
        candidate_package_identity(_candidate("b" * 64)), version="9999"
    )
    same = _package(candidate_package_identity(candidate), version="0")

    update = assess_component_update(
        _resolution(
            source=ResolutionSource.MANAGED,
            health=HealthState.AVAILABLE,
            managed_health=HealthState.AVAILABLE,
            managed_package=different,
        ),
        candidate,
    )
    current = assess_component_update(
        _resolution(
            source=ResolutionSource.MANAGED,
            health=HealthState.AVAILABLE,
            managed_health=HealthState.AVAILABLE,
            managed_package=same,
        ),
        candidate,
    )

    assert update.disposition is UpdateDisposition.UPDATE_AVAILABLE
    assert current.disposition is UpdateDisposition.UP_TO_DATE


def test_update_assessment_and_nested_identities_are_immutable():
    candidate = _candidate()
    managed = _package(candidate_package_identity(candidate))
    assessment = assess_component_update(
        _resolution(
            source=ResolutionSource.MANAGED,
            health=HealthState.AVAILABLE,
            managed_health=HealthState.AVAILABLE,
            managed_package=managed,
        ),
        candidate,
    )

    assert isinstance(assessment, ComponentUpdateAssessment)
    with pytest.raises(FrozenInstanceError):
        assessment.disposition = UpdateDisposition.MISSING
    with pytest.raises(TypeError):
        assessment.candidate_identity["artifacts"] = ()
    with pytest.raises(TypeError):
        assessment.candidate_identity["artifacts"][0]["filename"] = "other.exe"
