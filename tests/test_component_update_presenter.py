from __future__ import annotations

import math
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from gui.component_update_presenter import (
    ComponentUpdateAction,
    ComponentUpdatePresenter,
    ComponentUpdateViewState,
)
from gui.transfer_progress import (
    TransferEstimate,
    TransferProgressEstimator,
    format_bytes,
    format_eta,
    format_speed,
)
from subforge_app.components import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentKind,
    ComponentSpec,
    HealthState,
    InstalledFileInfo,
    InstalledPackageInfo,
    InstalledPackageOrigin,
    OperationPhase,
    OperationSnapshot,
    RequiredFile,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
    UpdateDisposition,
    candidate_package_identity,
)


SPEC = ComponentSpec(
    id="engine",
    display_name="Engine",
    kind=ComponentKind.EXECUTABLE,
    required_files=(RequiredFile("engine.exe", executable=True),),
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _candidate(
    digest: str = "a" * 64,
    *,
    version: str = "candidate-v1",
    source: SourceKind = SourceKind.OFFICIAL,
    size: int = 1_000,
) -> ComponentCandidate:
    return ComponentCandidate(
        component_id="engine",
        version=version,
        artifacts=(
            ArtifactCandidate(
                url="https://downloads.example/engine.exe",
                filename="engine.exe",
                sha256=digest,
                size=size,
                source_type="direct",
            ),
        ),
        source_kind=source,
    )


def _package(
    identity,
    *,
    version: str = "installed-v1",
    root: Path = Path("packages/engine/installed-v1"),
) -> InstalledPackageInfo:
    return InstalledPackageInfo(
        component_id="engine",
        version=version,
        package_identity=identity,
        source_kind=InstalledPackageOrigin.OFFICIAL,
        installed_at="2026-08-26T00:00:00+00:00",
        package_root=root,
        files=(InstalledFileInfo("engine.exe", 12, "f" * 64),),
    )


def _resolution(
    *,
    source: ResolutionSource,
    health: HealthState,
    managed_health: HealthState = HealthState.MISSING,
    managed_package: InstalledPackageInfo | None = None,
    reported_version: str | None = None,
    root: Path | None = None,
) -> ResolvedComponent:
    if root is None and health is not HealthState.MISSING:
        root = Path("current")
    return ResolvedComponent(
        spec=SPEC,
        source=source,
        health=health,
        root=root,
        files=(root / "engine.exe",)
        if root is not None and health is HealthState.AVAILABLE
        else (),
        managed_health=managed_health,
        managed_package=managed_package,
        reported_version=reported_version,
    )


def _case(disposition: UpdateDisposition):
    candidate = _candidate()
    if disposition is UpdateDisposition.UNKNOWN:
        return (
            _resolution(source=ResolutionSource.MISSING, health=HealthState.MISSING),
            None,
        )
    if disposition is UpdateDisposition.MISSING:
        return (
            _resolution(source=ResolutionSource.MISSING, health=HealthState.MISSING),
            candidate,
        )
    if disposition is UpdateDisposition.REPAIR_NEEDED:
        return (
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.INVALID,
                managed_health=HealthState.INVALID,
            ),
            candidate,
        )
    if disposition is UpdateDisposition.UP_TO_DATE:
        return (
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                managed_health=HealthState.AVAILABLE,
                managed_package=_package(candidate_package_identity(candidate)),
            ),
            candidate,
        )
    if disposition is UpdateDisposition.UPDATE_AVAILABLE:
        return (
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                managed_health=HealthState.AVAILABLE,
                managed_package=_package(
                    candidate_package_identity(_candidate("b" * 64))
                ),
            ),
            candidate,
        )
    if disposition is UpdateDisposition.EXTERNAL_AVAILABLE:
        return (
            _resolution(source=ResolutionSource.PATH, health=HealthState.AVAILABLE),
            candidate,
        )
    if disposition is UpdateDisposition.COMPARISON_UNAVAILABLE:
        return (
            _resolution(
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                managed_health=HealthState.AVAILABLE,
                managed_package=_package(None),
            ),
            candidate,
        )
    raise AssertionError(disposition)


def _snapshot(
    phase: OperationPhase,
    candidate: ComponentCandidate | None,
    *,
    operation_id: str = "operation",
    error: str | None = None,
    bytes_done: int = 0,
    bytes_total: int | None = None,
    committing: bool = False,
    requested_version: str | None = None,
) -> OperationSnapshot:
    return OperationSnapshot(
        operation_id=operation_id,
        component_id="engine",
        phase=phase,
        candidate=candidate,
        error=error,
        bytes_done=bytes_done,
        bytes_total=bytes_total,
        committing=committing,
        requested_version=requested_version,
    )


READY_ACTIONS = {
    UpdateDisposition.UNKNOWN: ComponentUpdateAction.CHECK,
    UpdateDisposition.MISSING: ComponentUpdateAction.INSTALL,
    UpdateDisposition.REPAIR_NEEDED: ComponentUpdateAction.REPAIR,
    UpdateDisposition.UP_TO_DATE: ComponentUpdateAction.CHECK,
    UpdateDisposition.UPDATE_AVAILABLE: ComponentUpdateAction.UPDATE,
    UpdateDisposition.EXTERNAL_AVAILABLE: ComponentUpdateAction.INSTALL_MANAGED_COPY,
    UpdateDisposition.COMPARISON_UNAVAILABLE: ComponentUpdateAction.INSTALL,
}


def test_historical_ready_state_keeps_requested_version_visible():
    candidate = _candidate(version="old-release")
    presenter = ComponentUpdatePresenter(
        "engine",
        _resolution(source=ResolutionSource.MISSING, health=HealthState.MISSING),
        _snapshot(
            OperationPhase.READY,
            candidate,
            requested_version="old-release",
        ),
    )

    state = presenter.view_state

    assert state.requested_version == "old-release"
    assert state.selected_version is True
    assert state.status_text == "所选版本可安装"
    assert state.summary_text == "所选版本 old-release · 可安装"
    assert state.primary_action is ComponentUpdateAction.INSTALL


@pytest.mark.parametrize("disposition", list(UpdateDisposition))
def test_ready_capabilities_cover_every_disposition(disposition):
    resolution, candidate = _case(disposition)
    presenter = ComponentUpdatePresenter("engine", resolution)

    assert presenter.apply_snapshot(_snapshot(OperationPhase.READY, candidate))
    state = presenter.view_state

    assert state.disposition is disposition
    assert state.primary_action is READY_ACTIONS[disposition]
    assert ComponentUpdateAction.DETAILS in state.secondary_actions
    if candidate is not None:
        assert ComponentUpdateAction.IMPORT_LOCAL in state.secondary_actions
        assert ComponentUpdateAction.CANCEL in state.secondary_actions
    else:
        assert ComponentUpdateAction.IMPORT_LOCAL not in state.secondary_actions
    assert state.primary_action not in state.secondary_actions


@pytest.mark.parametrize("disposition", list(UpdateDisposition))
@pytest.mark.parametrize(
    "phase",
    [
        OperationPhase.QUERYING_UPSTREAM,
        OperationPhase.QUERYING_FALLBACK,
        OperationPhase.DOWNLOADING,
        OperationPhase.VERIFYING,
        OperationPhase.INSTALLING,
        OperationPhase.CANCELLING,
    ],
)
def test_busy_phases_override_every_disposition(disposition, phase):
    resolution, candidate = _case(disposition)
    presenter = ComponentUpdatePresenter("engine", resolution)
    progress = {"bytes_done": 100, "bytes_total": 1_000} if phase is OperationPhase.DOWNLOADING else {}

    presenter.apply_snapshot(_snapshot(phase, candidate, **progress))
    state = presenter.view_state

    assert state.disposition is disposition
    assert state.primary_action is None
    assert ComponentUpdateAction.DETAILS in state.secondary_actions
    if phase is OperationPhase.CANCELLING:
        assert ComponentUpdateAction.CANCEL not in state.secondary_actions
    else:
        assert ComponentUpdateAction.CANCEL in state.secondary_actions


@pytest.mark.parametrize("phase", [OperationPhase.FAILED, OperationPhase.CANCELLED])
def test_failed_and_cancelled_are_retryable(phase):
    resolution, candidate = _case(UpdateDisposition.UPDATE_AVAILABLE)
    state = ComponentUpdatePresenter(
        "engine", resolution, _snapshot(phase, candidate, error="raw backend detail")
    ).view_state

    assert state.primary_action is ComponentUpdateAction.RETRY
    assert state.error_summary == "组件操作失败"
    assert state.error_details == "raw backend detail"
    assert state.progress_percent is None


def test_fallback_awaiting_consent_has_only_cancel_and_details():
    resolution, candidate = _case(UpdateDisposition.EXTERNAL_AVAILABLE)
    state = ComponentUpdatePresenter(
        "engine",
        resolution,
        _snapshot(
            OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
            candidate,
            error="official endpoint detail",
        ),
    ).view_state

    assert state.primary_action is None
    assert state.secondary_actions == (
        ComponentUpdateAction.DETAILS,
        ComponentUpdateAction.CANCEL,
    )
    assert state.error_details == "official endpoint detail"


def test_committing_is_not_cancellable_and_never_offers_cancel():
    resolution, candidate = _case(UpdateDisposition.UPDATE_AVAILABLE)
    state = ComponentUpdatePresenter(
        "engine",
        resolution,
        _snapshot(OperationPhase.INSTALLING, candidate, committing=True),
    ).view_state

    assert state.committing is True
    assert state.cancellable is False
    assert state.primary_action is None
    assert ComponentUpdateAction.CANCEL not in state.secondary_actions
    assert "暂不可取消" in state.status_text


def test_external_comparison_unavailable_installs_a_managed_copy():
    candidate = _candidate()
    resolution = _resolution(
        source=ResolutionSource.EXPLICIT,
        health=HealthState.AVAILABLE,
        managed_health=HealthState.AVAILABLE,
        managed_package=_package(None),
    )
    state = ComponentUpdatePresenter(
        "engine", resolution, _snapshot(OperationPhase.READY, candidate)
    ).view_state

    assert state.disposition is UpdateDisposition.COMPARISON_UNAVAILABLE
    assert state.primary_action is ComponentUpdateAction.INSTALL_MANAGED_COPY


def test_shadowed_managed_copy_is_named_after_resolver_confirmation():
    candidate = _candidate()
    resolution = _resolution(
        source=ResolutionSource.PATH,
        health=HealthState.AVAILABLE,
        managed_health=HealthState.AVAILABLE,
        managed_package=_package(candidate_package_identity(candidate)),
    )

    state = ComponentUpdatePresenter("engine", resolution).view_state

    assert state.summary_text == "托管副本已安装 · 外部组件仍优先"


def test_no_snapshot_never_auto_installs_missing_or_invalid_components():
    missing, _candidate_value = _case(UpdateDisposition.MISSING)
    invalid, _candidate_value = _case(UpdateDisposition.REPAIR_NEEDED)

    assert (
        ComponentUpdatePresenter("engine", missing).view_state.primary_action
        is ComponentUpdateAction.CHECK
    )
    assert (
        ComponentUpdatePresenter("engine", invalid).view_state.primary_action
        is ComponentUpdateAction.CHECK
    )


def test_actions_are_stable_enums_and_do_not_depend_on_button_copy():
    resolution, candidate = _case(UpdateDisposition.UPDATE_AVAILABLE)
    state = ComponentUpdatePresenter(
        "engine", resolution, _snapshot(OperationPhase.READY, candidate)
    ).view_state

    assert state.primary_action is ComponentUpdateAction.UPDATE
    assert all(isinstance(action, ComponentUpdateAction) for action in state.secondary_actions)
    assert ComponentUpdateAction.UPDATE.value == "update"
    assert ComponentUpdateAction.INSTALL_MANAGED_COPY.value == "install_managed_copy"


def test_view_state_is_frozen_and_complete():
    resolution, candidate = _case(UpdateDisposition.MISSING)
    state = ComponentUpdatePresenter(
        "engine", resolution, _snapshot(OperationPhase.READY, candidate)
    ).render()

    assert isinstance(state, ComponentUpdateViewState)
    assert state.component_id == "engine"
    assert state.name == "Engine"
    assert state.description
    assert state.total_size == 1_000
    assert state.summary_text == "未安装 · 已取得可信安装候选"
    assert state.show_progress is False
    assert state.import_enabled is True
    assert state.import_tooltip == "导入已检查的离线制品"
    with pytest.raises(FrozenInstanceError):
        state.status_text = "changed"


def test_resolution_pending_and_error_are_pure_presenter_states():
    presenter = ComponentUpdatePresenter("engine")

    pending = presenter.view_state
    assert pending.health is None
    assert pending.primary_action is None
    assert "正在检查" in pending.status_text
    assert pending.import_enabled is False
    assert "先检查组件" in pending.import_tooltip

    failed = presenter.set_resolution_error("resolver raw detail")
    assert failed.primary_action is ComponentUpdateAction.CHECK
    assert failed.error_summary == "组件状态检查失败"
    assert failed.error_details == "resolver raw detail"

    resolution, _candidate_value = _case(UpdateDisposition.MISSING)
    resolved = presenter.apply_resolution(resolution)
    assert resolved.error_summary is None
    assert resolved.error_details is None


def test_local_resolution_error_preserves_upstream_operation_and_accepts_its_result():
    _resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine")
    querying = _snapshot(OperationPhase.QUERYING_UPSTREAM, candidate)
    assert presenter.apply_snapshot(querying)
    presenter.set_resolution_error("local payload unreadable")
    assert presenter.snapshot is querying
    assert presenter.apply_snapshot(_snapshot(OperationPhase.READY, candidate))
    assert presenter.snapshot.phase is OperationPhase.READY
    assert presenter.view_state.error_details == "local payload unreadable"


def test_complete_waits_for_resolver_confirmation_then_returns_to_normal_state():
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution)
    presenter.apply_snapshot(_snapshot(OperationPhase.COMPLETE, candidate))

    assert presenter.view_state.primary_action is None
    assert presenter.view_state.summary_text == "安装完成，正在确认实际生效版本"
    assert presenter.apply_resolution(resolution).primary_action is ComponentUpdateAction.CHECK
    assert presenter.current_operation_id is None


def test_operation_switch_clears_candidate_error_and_samples_and_rejects_old_snapshot():
    clock = FakeClock()
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution, clock=clock)
    old = _snapshot(
        OperationPhase.DOWNLOADING,
        candidate,
        operation_id="old",
        error="old error",
        bytes_done=100,
        bytes_total=1_000,
    )
    presenter.apply_snapshot(old)
    clock.advance(2)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.DOWNLOADING,
            candidate,
            operation_id="old",
            error="old error",
            bytes_done=300,
            bytes_total=1_000,
        )
    )
    assert presenter.view_state.speed_bps == pytest.approx(100)

    new = _snapshot(OperationPhase.QUERYING_UPSTREAM, None, operation_id="new")
    assert presenter.apply_snapshot(new) is True
    state = presenter.view_state
    assert state.operation_id == "new"
    assert state.available_version is None
    assert state.error_summary is None
    assert state.error_details is None
    assert state.speed_bps == 0
    assert state.eta_seconds is None

    assert presenter.apply_snapshot(old) is False
    assert presenter.view_state.operation_id == "new"


def test_expected_operation_guard_rejects_an_unexpected_snapshot():
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution)
    presenter.expect_operation("expected")

    assert (
        presenter.apply_snapshot(
            _snapshot(OperationPhase.READY, candidate, operation_id="stale")
        )
        is False
    )
    assert presenter.view_state.operation_id is None
    assert presenter.apply_snapshot(
        _snapshot(OperationPhase.READY, candidate, operation_id="expected")
    )


def test_terminal_operation_rejects_late_non_terminal_snapshot():
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution)
    complete = _snapshot(
        OperationPhase.COMPLETE,
        candidate,
        operation_id="same",
        bytes_done=1_000,
        bytes_total=1_000,
    )
    late = _snapshot(
        OperationPhase.DOWNLOADING,
        candidate,
        operation_id="same",
        bytes_done=900,
        bytes_total=1_000,
    )

    assert presenter.apply_snapshot(complete)
    assert presenter.apply_snapshot(late) is False
    assert presenter.view_state.operation_phase is OperationPhase.COMPLETE
    assert presenter.view_state.progress_percent == 100


def test_same_operation_snapshot_without_error_clears_previous_error():
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.QUERYING_UPSTREAM,
            candidate,
            operation_id="same",
            error="temporary raw detail",
        )
    )
    assert presenter.view_state.error_details == "temporary raw detail"

    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.QUERYING_FALLBACK,
            None,
            operation_id="same",
        )
    )
    assert presenter.view_state.error_summary is None
    assert presenter.view_state.error_details is None
    assert presenter.view_state.available_version is None


def test_bytes_rollback_resets_presenter_speed_sample():
    clock = FakeClock()
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution, clock=clock)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.DOWNLOADING,
            candidate,
            bytes_done=200,
            bytes_total=1_000,
        )
    )
    clock.advance(2)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.DOWNLOADING,
            candidate,
            bytes_done=600,
            bytes_total=1_000,
        )
    )
    assert presenter.view_state.speed_bps == pytest.approx(200)

    clock.advance(1)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.DOWNLOADING,
            candidate,
            bytes_done=100,
            bytes_total=1_000,
        )
    )
    assert presenter.view_state.speed_bps == 0
    assert presenter.view_state.eta_seconds is None


def test_leaving_download_clears_speed_and_eta():
    clock = FakeClock()
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution, clock=clock)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.DOWNLOADING,
            candidate,
            bytes_done=0,
            bytes_total=1_000,
        )
    )
    clock.advance(2)
    presenter.apply_snapshot(
        _snapshot(
            OperationPhase.DOWNLOADING,
            candidate,
            bytes_done=200,
            bytes_total=1_000,
        )
    )
    assert presenter.view_state.speed_bps > 0
    assert presenter.view_state.eta_seconds is not None

    presenter.apply_snapshot(_snapshot(OperationPhase.VERIFYING, candidate))
    assert presenter.view_state.speed_bps == 0
    assert presenter.view_state.eta_seconds is None


def test_unknown_total_is_indeterminate_and_has_no_eta():
    clock = FakeClock()
    resolution, candidate = _case(UpdateDisposition.MISSING)
    presenter = ComponentUpdatePresenter("engine", resolution, clock=clock)
    presenter.apply_snapshot(
        _snapshot(OperationPhase.DOWNLOADING, candidate, bytes_done=100)
    )
    clock.advance(2)
    presenter.apply_snapshot(
        _snapshot(OperationPhase.DOWNLOADING, candidate, bytes_done=300)
    )

    state = presenter.view_state
    assert state.bytes_total is None
    assert state.progress_percent is None
    assert state.indeterminate is True
    assert state.speed_bps == pytest.approx(100)
    assert state.eta_seconds is None
    assert "已完成" in state.status_text


def test_long_versions_and_paths_do_not_change_business_capabilities():
    long_version = "release-" + "v" * 2_000
    long_root = Path("C:/") / ("nested-" + "x" * 1_000)
    candidate = _candidate(version=long_version)
    resolution = _resolution(
        source=ResolutionSource.PATH,
        health=HealthState.AVAILABLE,
        reported_version="installed-" + "z" * 2_000,
        root=long_root,
    )
    state = ComponentUpdatePresenter(
        "engine", resolution, _snapshot(OperationPhase.READY, candidate)
    ).view_state

    assert state.available_version == long_version
    assert state.resolution_path is not None and len(state.resolution_path) > 1_000
    assert state.primary_action is ComponentUpdateAction.INSTALL_MANAGED_COPY
    assert ComponentUpdateAction.OPEN_FOLDER in state.secondary_actions


def test_transfer_estimator_uses_fake_clock_for_speed_and_eta():
    clock = FakeClock()
    estimator = TransferProgressEstimator(clock=clock, min_speed_bps=10)

    first = estimator.update("one", 0, 1_000)
    assert first == TransferEstimate("one", 0, 1_000, 0.0, None)

    clock.advance(2)
    estimate = estimator.update("one", 200, 1_000)
    assert estimate.speed_bps == pytest.approx(100)
    assert estimate.eta_seconds == pytest.approx(8)
    assert estimate.progress_percent == pytest.approx(20)


def test_transfer_estimator_resets_on_operation_change_rollback_and_reset():
    clock = FakeClock()
    estimator = TransferProgressEstimator(clock=clock)
    estimator.update("one", 100, 1_000)
    clock.advance(2)
    assert estimator.update("one", 300, 1_000).speed_bps == pytest.approx(100)

    clock.advance(1)
    assert estimator.update("two", 400, 1_000).speed_bps == 0
    clock.advance(1)
    assert estimator.update("two", 200, 1_000).speed_bps == 0

    estimator.reset()
    assert estimator.operation_id is None
    assert estimator.estimate is None


def test_transfer_estimator_handles_unknown_total_stalls_threshold_and_eta_cap():
    clock = FakeClock()
    estimator = TransferProgressEstimator(
        clock=clock,
        min_speed_bps=10,
        stall_seconds=3,
        max_eta_seconds=20,
    )
    estimator.update("one", 0, None)
    clock.advance(2)
    unknown = estimator.update("one", 100, None)
    assert unknown.speed_bps == pytest.approx(50)
    assert unknown.eta_seconds is None

    clock.advance(3)
    stalled = estimator.update("one", 100, None)
    assert stalled.speed_bps == 0

    estimator.reset()
    capped_first = estimator.update("two", 0, 10_000)
    assert capped_first.eta_seconds is None
    clock.advance(2)
    capped = estimator.update("two", 20, 10_000)
    assert capped.speed_bps == pytest.approx(10)
    assert capped.eta_seconds == 20


def test_transfer_formatters_use_binary_units_and_sanitize_numbers():
    assert format_bytes(0) == "0 B"
    assert format_bytes(1024) == "1.0 KiB"
    assert format_bytes(1024**2) == "1.0 MiB"
    assert format_bytes(1024**3) == "1.0 GiB"
    assert format_bytes(1024**4) == "1.0 TiB"
    assert format_bytes(-100) == "0 B"
    assert format_bytes(math.inf) == "0 B"
    assert format_bytes(math.nan) == "0 B"
    assert format_speed(1024) == "1.0 KiB/s"
    assert format_speed(None) == "-"
    assert format_speed(-1) == "0 B/s"
    assert format_eta(6) == "6 秒"
    assert format_eta(65) == "1 分钟 5 秒"
    assert format_eta(3600) == "1 小时"
    assert format_eta(7 * 24 * 60 * 60) == "较长时间"
    assert format_eta(math.inf) == "较长时间"
    assert format_eta(math.nan) == "-"
    assert format_eta(-10) == "0 秒"
