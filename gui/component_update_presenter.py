"""Pure presenter for component-update cards and pages.

This module deliberately has no Qt, filesystem, or network dependency.  It owns
all action capabilities and display state so widgets never need to infer an
action from button text or mutate a partially rendered operation state.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from gui.transfer_progress import (
    TransferEstimate,
    TransferProgressEstimator,
    format_bytes,
    format_eta,
    format_speed,
)
from subforge_app.components import (
    ComponentCandidate,
    ComponentKind,
    ComponentUpdateAssessment,
    HealthState,
    OperationPhase,
    OperationSnapshot,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
    UpdateDisposition,
    assess_component_update,
)


class ComponentUpdateAction(str, Enum):
    """Stable action vocabulary emitted by the component-update UI."""

    CHECK = "check"
    INSTALL = "install"
    UPDATE = "update"
    REPAIR = "repair"
    INSTALL_MANAGED_COPY = "install_managed_copy"
    RETRY = "retry"
    CANCEL = "cancel"
    DETAILS = "details"
    OPEN_FOLDER = "open_folder"
    IMPORT_LOCAL = "import_local"


@dataclass(frozen=True, slots=True)
class ComponentUpdateViewState:
    """Complete immutable render model for one component-update card."""

    component_id: str
    name: str
    description: str
    resolution_source: ResolutionSource | None
    resolution_path: str | None
    managed_path: str | None
    health: HealthState | None
    installed_version: str | None
    available_version: str | None
    requested_version: str | None
    selected_version: bool
    disposition: UpdateDisposition
    operation_phase: OperationPhase
    source_kind: SourceKind | None
    total_size: int
    bytes_done: int
    bytes_total: int | None
    speed_bps: float
    eta_seconds: float | None
    committing: bool
    cancellable: bool
    primary_action: ComponentUpdateAction | None
    secondary_actions: tuple[ComponentUpdateAction, ...]
    status_text: str
    summary_text: str
    summary_tooltip: str
    show_progress: bool
    import_enabled: bool
    import_tooltip: str
    error_summary: str | None
    error_details: str | None
    operation_id: str | None
    progress_percent: float | None
    indeterminate: bool
    badge_text: str
    current_source_text: str
    candidate_source_text: str


_SOURCE_TEXT = {
    ResolutionSource.EXPLICIT: "显式路径",
    ResolutionSource.USER_OVERRIDE: "用户指定",
    ResolutionSource.MANAGED: "托管安装",
    ResolutionSource.LEGACY: "旧版路径",
    ResolutionSource.PATH: "系统 PATH",
    ResolutionSource.MISSING: "未找到",
}

_CANDIDATE_SOURCE_TEXT = {
    SourceKind.OFFICIAL: "官方来源",
    SourceKind.FALLBACK: "兜底来源",
}

_DESCRIPTION_BY_ID = {
    "yt-dlp": "在线视频下载与媒体信息解析工具",
    "ffmpeg": "视频编解码与媒体处理工具包",
    "deno": "脚本运行时与辅助解析工具",
    "pot-provider": "YouTube PO Token 获取支持组件",
    "whisper-cpu": "本地 CPU 语音识别运行组件",
    "whisper-cuda": "本地 CUDA 语音识别运行组件",
    "whisper-vad:silero": "语音活动检测模型",
}

_DESCRIPTION_BY_KIND = {
    ComponentKind.EXECUTABLE: "本地命令行工具",
    ComponentKind.BUNDLE: "本地运行组件包",
    ComponentKind.MODEL: "本地模型资源",
    ComponentKind.DICTIONARY: "本地拼写检查词典",
}

_BUSY_PHASES = frozenset(
    {
        OperationPhase.QUERYING_UPSTREAM,
        OperationPhase.QUERYING_FALLBACK,
        OperationPhase.DOWNLOADING,
        OperationPhase.VERIFYING,
        OperationPhase.INSTALLING,
        OperationPhase.CANCELLING,
    }
)

_TERMINAL_PHASES = frozenset(
    {
        OperationPhase.COMPLETE,
        OperationPhase.CANCELLED,
        OperationPhase.FAILED,
    }
)


class ComponentUpdatePresenter:
    """Reduce resolution and operation snapshots into one immutable view state.

    One presenter represents exactly one ``component_id``.  Operation IDs already
    replaced by a newer operation are remembered and rejected, and callers that
    know the operation they expect may set an explicit guard with
    :meth:`expect_operation`.
    """

    def __init__(
        self,
        component_id: str,
        resolved: ResolvedComponent | None = None,
        snapshot: OperationSnapshot | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(component_id, str) or not component_id:
            raise ValueError("component_id must not be empty")
        self.component_id = component_id
        self._resolved: ResolvedComponent | None = None
        self._resolution_pending = resolved is None
        self._resolution_error: str | None = None
        self._snapshot: OperationSnapshot | None = None
        self._assessment: ComponentUpdateAssessment | None = None
        self._transfer = TransferProgressEstimator(clock=clock)
        self._transfer_estimate: TransferEstimate | None = None
        self._expected_operation_id: str | None = None
        self._retired_operation_ids: set[str] = set()

        if resolved is not None:
            self._set_resolution(resolved)
        if snapshot is not None:
            self._apply_snapshot(snapshot)
        self._view_state = self._build_view_state()

    @property
    def resolved(self) -> ResolvedComponent | None:
        return self._resolved

    @property
    def snapshot(self) -> OperationSnapshot | None:
        return self._snapshot

    @property
    def assessment(self) -> ComponentUpdateAssessment | None:
        return self._assessment

    @property
    def expected_operation_id(self) -> str | None:
        return self._expected_operation_id

    @property
    def current_operation_id(self) -> str | None:
        return self._snapshot.operation_id if self._snapshot is not None else None

    @property
    def view_state(self) -> ComponentUpdateViewState:
        return self._view_state

    def render(self) -> ComponentUpdateViewState:
        """Recompute and return the complete immutable view state."""

        self._view_state = self._build_view_state()
        return self._view_state

    def update(
        self,
        resolved: ResolvedComponent,
        snapshot: OperationSnapshot | None,
        *,
        expected_operation_id: str | None = None,
    ) -> ComponentUpdateViewState:
        """Apply the latest inputs together and return the resulting view state."""

        self._set_resolution(resolved)
        if expected_operation_id is not None:
            self._expect_operation(expected_operation_id)
        if snapshot is None:
            self._clear_operation(retire_current=True, clear_expected=False)
        else:
            self._apply_snapshot(snapshot)
        return self.render()

    def apply_resolution(self, resolved: ResolvedComponent) -> ComponentUpdateViewState:
        """Replace the local resolution and clear any prior resolution error."""

        self._set_resolution(resolved)
        # COMPLETE only says that the installer finished.  A fresh resolver result
        # decides whether the managed copy is now the component actually in use.
        if self._snapshot is not None and self._snapshot.phase is OperationPhase.COMPLETE:
            self._clear_operation(retire_current=True, clear_expected=False)
        return self.render()

    def set_resolution_pending(self) -> ComponentUpdateViewState:
        """Represent the initial asynchronous local-resolution state."""

        self._resolved = None
        self._assessment = None
        self._resolution_pending = True
        self._resolution_error = None
        self._clear_operation(retire_current=True, clear_expected=True)
        return self.render()

    def set_resolution_error(self, message: str) -> ComponentUpdateViewState:
        """Represent a failed local resolution without exposing widget concerns."""

        if not isinstance(message, str):
            raise TypeError("resolution error must be text")
        self._resolved = None
        self._assessment = None
        self._resolution_pending = False
        self._resolution_error = message
        # Local verification and upstream queries have independent lifetimes.
        # Retiring a querying operation here would reject its later READY/FAILED
        # snapshot and leave the page's batch permanently waiting for that row.
        return self.render()

    def expect_operation(self, operation_id: str | None) -> ComponentUpdateViewState:
        """Set an operation guard before accepting asynchronous snapshots.

        Passing ``None`` removes only the explicit guard.  It does not make IDs
        from already replaced operations current again.
        """

        if operation_id is not None and (
            not isinstance(operation_id, str) or not operation_id
        ):
            raise ValueError("operation_id must be non-empty text or None")
        if operation_id is None:
            self._expected_operation_id = None
        else:
            self._expect_operation(operation_id)
        return self.render()

    def apply_snapshot(
        self,
        snapshot: OperationSnapshot | None,
        *,
        expected_operation_id: str | None = None,
    ) -> bool:
        """Apply a current snapshot and return whether it was accepted.

        ``None`` clears the current operation.  A component mismatch, an explicit
        expected-operation mismatch, a retired operation, or a non-terminal
        snapshot arriving after a terminal snapshot is rejected without changing
        the rendered state.
        """

        if snapshot is None:
            if expected_operation_id is not None:
                self._expect_operation(expected_operation_id)
            self._clear_operation(retire_current=True, clear_expected=False)
            self.render()
            return True

        if expected_operation_id is not None and (
            snapshot.operation_id != expected_operation_id
        ):
            return False
        if expected_operation_id is not None:
            self._expect_operation(expected_operation_id)
        accepted = self._apply_snapshot(snapshot)
        if accepted:
            self.render()
        return accepted

    def clear_operation(self) -> ComponentUpdateViewState:
        """Retire and clear the current operation and its transient display data."""

        self._clear_operation(retire_current=True, clear_expected=True)
        return self.render()

    def _set_resolution(self, resolved: ResolvedComponent) -> None:
        if not isinstance(resolved, ResolvedComponent):
            raise TypeError("resolved must be a ResolvedComponent")
        if resolved.component_id != self.component_id:
            raise ValueError("resolved component does not match this presenter")
        self._resolved = resolved
        self._resolution_pending = False
        self._resolution_error = None
        self._refresh_assessment()

    def _expect_operation(self, operation_id: str) -> None:
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError("operation_id must not be empty")
        old_expected = self._expected_operation_id
        current_id = self.current_operation_id
        if old_expected is not None and old_expected != operation_id:
            self._retired_operation_ids.add(old_expected)
        if current_id is not None and current_id != operation_id:
            self._retired_operation_ids.add(current_id)
            self._clear_operation(retire_current=False, clear_expected=False)
        self._expected_operation_id = operation_id

    def _apply_snapshot(self, snapshot: OperationSnapshot) -> bool:
        if not isinstance(snapshot, OperationSnapshot):
            raise TypeError("snapshot must be an OperationSnapshot")
        if snapshot.component_id != self.component_id:
            return False
        if (
            self._expected_operation_id is not None
            and snapshot.operation_id != self._expected_operation_id
        ):
            return False
        if snapshot.operation_id in self._retired_operation_ids:
            return False

        current = self._snapshot
        if current is not None and current.operation_id == snapshot.operation_id:
            if (
                current.phase in _TERMINAL_PHASES
                and snapshot.phase not in _TERMINAL_PHASES
            ):
                return False
        elif current is not None:
            self._retired_operation_ids.add(current.operation_id)
            self._clear_transient_operation_state()

        self._snapshot = snapshot
        if snapshot.phase is OperationPhase.DOWNLOADING:
            self._transfer_estimate = self._transfer.update(
                snapshot.operation_id,
                snapshot.bytes_done,
                snapshot.bytes_total,
            )
        else:
            self._transfer.reset()
            self._transfer_estimate = None
        self._refresh_assessment()
        return True

    def _clear_operation(
        self,
        *,
        retire_current: bool,
        clear_expected: bool,
    ) -> None:
        if retire_current and self._snapshot is not None:
            self._retired_operation_ids.add(self._snapshot.operation_id)
        self._snapshot = None
        if clear_expected:
            self._expected_operation_id = None
        self._clear_transient_operation_state()
        self._refresh_assessment()

    def _clear_transient_operation_state(self) -> None:
        self._transfer.reset()
        self._transfer_estimate = None

    def _refresh_assessment(self) -> None:
        if self._resolved is None:
            self._assessment = None
            return
        candidate = self._snapshot.candidate if self._snapshot is not None else None
        self._assessment = assess_component_update(self._resolved, candidate)

    def _build_view_state(self) -> ComponentUpdateViewState:
        resolved = self._resolved
        snapshot = self._snapshot
        assessment = self._assessment
        phase = snapshot.phase if snapshot is not None else OperationPhase.IDLE
        disposition = (
            assessment.disposition
            if assessment is not None
            else UpdateDisposition.UNKNOWN
        )

        resolution_path = _resolution_path(resolved)
        managed_path = _managed_path(resolved)
        local_path_available = resolution_path is not None or managed_path is not None
        primary, secondary = _capabilities(
            disposition=disposition,
            phase=phase,
            assessment=assessment,
            snapshot=snapshot,
            local_path_available=local_path_available,
            resolution_pending=self._resolution_pending,
            resolution_error=self._resolution_error,
        )

        bytes_done = snapshot.bytes_done if snapshot is not None else 0
        bytes_total = snapshot.bytes_total if snapshot is not None else None
        speed_bps = (
            self._transfer_estimate.speed_bps
            if phase is OperationPhase.DOWNLOADING
            and self._transfer_estimate is not None
            else 0.0
        )
        eta_seconds = (
            self._transfer_estimate.eta_seconds
            if phase is OperationPhase.DOWNLOADING
            and self._transfer_estimate is not None
            else None
        )
        progress_percent, indeterminate = _progress_display(
            phase, bytes_done, bytes_total
        )
        error_summary, error_details = _error_display(
            self._resolution_error, snapshot
        )
        status_text = _status_text(
            disposition=disposition,
            phase=phase,
            assessment=assessment,
            snapshot=snapshot,
            estimate=self._transfer_estimate,
            requested_version=(
                snapshot.requested_version if snapshot is not None else None
            ),
            resolution_pending=self._resolution_pending,
            resolution_error=self._resolution_error,
        )
        summary_text = _summary_text(
            disposition=disposition,
            phase=phase,
            assessment=assessment,
            snapshot=snapshot,
            status_text=status_text,
            requested_version=(
                snapshot.requested_version if snapshot is not None else None
            ),
            resolution_pending=self._resolution_pending,
            resolution_error=self._resolution_error,
        )

        spec = resolved.spec if resolved is not None else None
        source = resolved.source if resolved is not None else None
        source_kind = assessment.source_kind if assessment is not None else None
        committing = snapshot.committing if snapshot is not None else False
        cancellable = snapshot.cancellable if snapshot is not None else False
        candidate = snapshot.candidate if snapshot is not None else None

        state = ComponentUpdateViewState(
            component_id=self.component_id,
            name=spec.display_name if spec is not None else self.component_id,
            description=_component_description(self.component_id, spec.kind if spec else None),
            resolution_source=source,
            resolution_path=resolution_path,
            managed_path=managed_path,
            health=resolved.health if resolved is not None else None,
            installed_version=(
                assessment.installed_version if assessment is not None else None
            ),
            available_version=(
                assessment.available_version if assessment is not None else None
            ),
            requested_version=(
                snapshot.requested_version if snapshot is not None else None
            ),
            selected_version=(
                snapshot is not None and snapshot.requested_version is not None
            ),
            disposition=disposition,
            operation_phase=phase,
            source_kind=source_kind,
            total_size=(
                assessment.total_download_size if assessment is not None else 0
            ),
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            speed_bps=speed_bps,
            eta_seconds=eta_seconds,
            committing=committing,
            cancellable=cancellable,
            primary_action=primary,
            secondary_actions=secondary,
            status_text=status_text,
            summary_text=summary_text,
            summary_tooltip=error_details or summary_text,
            show_progress=phase in _BUSY_PHASES,
            import_enabled=(
                phase is OperationPhase.READY and _candidate_is_complete(candidate)
            ),
            import_tooltip=(
                "导入已检查的离线制品"
                if phase is OperationPhase.READY and _candidate_is_complete(candidate)
                else "先检查组件以取得可信的文件摘要和大小，之后才能验证并导入离线制品。"
            ),
            error_summary=error_summary,
            error_details=error_details,
            operation_id=snapshot.operation_id if snapshot is not None else None,
            progress_percent=progress_percent,
            indeterminate=indeterminate,
            badge_text=_badge_text(disposition, phase, committing),
            current_source_text=(
                _SOURCE_TEXT.get(source, source.value)
                if source is not None
                else ("正在检查" if self._resolution_pending else "未知")
            ),
            candidate_source_text=(
                _CANDIDATE_SOURCE_TEXT.get(candidate.source_kind, candidate.source_kind.value)
                if candidate is not None
                else "尚未检查"
            ),
        )
        if state.primary_action is not None and state.primary_action in state.secondary_actions:
            raise AssertionError("primary and secondary actions must not overlap")
        return state


def _resolution_path(resolved: ResolvedComponent | None) -> str | None:
    if resolved is None:
        return None
    path = resolved.path or resolved.root
    return str(path) if path is not None else None


def _managed_path(resolved: ResolvedComponent | None) -> str | None:
    if resolved is None:
        return None
    if resolved.managed_package is not None:
        return str(resolved.managed_package.package_root)
    if resolved.source is ResolutionSource.MANAGED and resolved.root is not None:
        return str(resolved.root)
    return None


def _component_description(
    component_id: str,
    kind: ComponentKind | None,
) -> str:
    known = _DESCRIPTION_BY_ID.get(component_id)
    if known is not None:
        return known
    if component_id.startswith("whisper-model:"):
        return "本地 Whisper 语音识别模型"
    if component_id.startswith("hunspell:"):
        return "本地 Hunspell 拼写检查词典"
    if kind is not None:
        return _DESCRIPTION_BY_KIND[kind]
    return "本地可选组件"


def _candidate_is_complete(candidate: ComponentCandidate | None) -> bool:
    # ComponentCandidate validates its artifacts at construction.  Keeping this
    # predicate explicit makes the READY capability rule visible and testable.
    return candidate is not None and bool(candidate.artifacts)


def _capabilities(
    *,
    disposition: UpdateDisposition,
    phase: OperationPhase,
    assessment: ComponentUpdateAssessment | None,
    snapshot: OperationSnapshot | None,
    local_path_available: bool,
    resolution_pending: bool,
    resolution_error: str | None,
) -> tuple[ComponentUpdateAction | None, tuple[ComponentUpdateAction, ...]]:
    details = [ComponentUpdateAction.DETAILS]
    if local_path_available:
        details.append(ComponentUpdateAction.OPEN_FOLDER)

    if resolution_pending:
        return None, tuple(details)
    if resolution_error is not None:
        return ComponentUpdateAction.CHECK, tuple(details)

    if phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT:
        fallback_actions = [ComponentUpdateAction.DETAILS]
        if snapshot is not None and snapshot.cancellable:
            fallback_actions.append(ComponentUpdateAction.CANCEL)
        return None, tuple(fallback_actions)

    if phase in _BUSY_PHASES:
        busy_actions = list(details)
        if (
            snapshot is not None
            and snapshot.cancellable
            and phase is not OperationPhase.CANCELLING
        ):
            busy_actions.append(ComponentUpdateAction.CANCEL)
        return None, tuple(busy_actions)

    if phase in {OperationPhase.FAILED, OperationPhase.CANCELLED}:
        return ComponentUpdateAction.RETRY, tuple(details)

    if phase is OperationPhase.COMPLETE:
        return None, tuple(details)

    if phase is OperationPhase.READY:
        current_is_external = bool(
            assessment is not None and assessment.current_is_external
        )
        primary_by_disposition = {
            UpdateDisposition.MISSING: ComponentUpdateAction.INSTALL,
            UpdateDisposition.REPAIR_NEEDED: ComponentUpdateAction.REPAIR,
            UpdateDisposition.UP_TO_DATE: ComponentUpdateAction.CHECK,
            UpdateDisposition.UPDATE_AVAILABLE: ComponentUpdateAction.UPDATE,
            UpdateDisposition.EXTERNAL_AVAILABLE: (
                ComponentUpdateAction.INSTALL_MANAGED_COPY
            ),
            UpdateDisposition.COMPARISON_UNAVAILABLE: (
                ComponentUpdateAction.INSTALL_MANAGED_COPY
                if current_is_external
                else ComponentUpdateAction.INSTALL
            ),
            UpdateDisposition.UNKNOWN: ComponentUpdateAction.CHECK,
        }
        ready_actions = list(details)
        if snapshot is not None and snapshot.cancellable:
            ready_actions.append(ComponentUpdateAction.CANCEL)
        if snapshot is not None and _candidate_is_complete(snapshot.candidate):
            ready_actions.append(ComponentUpdateAction.IMPORT_LOCAL)
        primary = primary_by_disposition[disposition]
        return primary, tuple(action for action in ready_actions if action is not primary)

    # IDLE or any future non-busy phase never auto-installs.
    return ComponentUpdateAction.CHECK, tuple(details)


def _progress_display(
    phase: OperationPhase,
    bytes_done: int,
    bytes_total: int | None,
) -> tuple[float | None, bool]:
    if phase in {OperationPhase.FAILED, OperationPhase.CANCELLED}:
        return None, False
    if phase is OperationPhase.COMPLETE:
        return 100.0, False
    if bytes_total is not None and bytes_total > 0:
        percent = max(0.0, min(100.0, bytes_done * 100.0 / bytes_total))
        return percent, False
    return None, phase in _BUSY_PHASES


def _error_display(
    resolution_error: str | None,
    snapshot: OperationSnapshot | None,
) -> tuple[str | None, str | None]:
    if resolution_error is not None:
        return "组件状态检查失败", resolution_error
    if snapshot is not None and snapshot.error is not None:
        return "组件操作失败", snapshot.error
    return None, None


def _status_text(
    *,
    disposition: UpdateDisposition,
    phase: OperationPhase,
    assessment: ComponentUpdateAssessment | None,
    snapshot: OperationSnapshot | None,
    estimate: TransferEstimate | None,
    requested_version: str | None,
    resolution_pending: bool,
    resolution_error: str | None,
) -> str:
    if resolution_pending:
        return "正在检查本地组件状态"
    if resolution_error is not None:
        return "本地组件状态检查失败，请重试"

    if phase is OperationPhase.QUERYING_UPSTREAM:
        return "正在检查官方来源"
    if phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT:
        return "官方来源不可用，等待选择是否使用兜底来源"
    if phase is OperationPhase.QUERYING_FALLBACK:
        return "正在检查兜底来源"
    if phase is OperationPhase.DOWNLOADING:
        return _download_status(snapshot, estimate)
    if phase is OperationPhase.VERIFYING:
        return "正在校验安装包"
    if phase is OperationPhase.INSTALLING:
        if snapshot is not None and snapshot.committing:
            return "正在提交安装，暂不可取消"
        return "正在安装组件"
    if phase is OperationPhase.COMPLETE:
        if assessment is not None and assessment.managed_shadowed:
            return "安装完成；外部组件仍优先于托管副本"
        return "组件安装完成"
    if phase is OperationPhase.CANCELLING:
        return "正在取消组件操作"
    if phase is OperationPhase.CANCELLED:
        return "组件操作已取消"
    if phase is OperationPhase.FAILED:
        return "组件操作失败，可以重试"
    if phase is OperationPhase.READY:
        if requested_version is not None:
            if disposition is UpdateDisposition.UP_TO_DATE:
                return "所选版本已安装"
            return "所选版本可安装"
        return {
            UpdateDisposition.UNKNOWN: "更新信息尚不完整，请重新检查",
            UpdateDisposition.MISSING: "安装包已就绪，可以安装",
            UpdateDisposition.REPAIR_NEEDED: "修复包已就绪，可以修复安装",
            UpdateDisposition.UP_TO_DATE: "当前组件已是最新版本",
            UpdateDisposition.UPDATE_AVAILABLE: "发现可用更新",
            UpdateDisposition.EXTERNAL_AVAILABLE: "检测到外部组件，可安装托管副本",
            UpdateDisposition.COMPARISON_UNAVAILABLE: (
                "无法比较当前组件，可安装托管副本"
                if assessment is not None and assessment.current_is_external
                else "无法比较现有托管包，可重新安装"
            ),
        }[disposition]

    return {
        UpdateDisposition.UNKNOWN: "尚未检查组件更新",
        UpdateDisposition.MISSING: "本地组件缺失，请先检查更新",
        UpdateDisposition.REPAIR_NEEDED: "本地组件安装无效，请先检查更新",
        UpdateDisposition.UP_TO_DATE: "当前组件已是最新版本",
        UpdateDisposition.UPDATE_AVAILABLE: "发现可用更新",
        UpdateDisposition.EXTERNAL_AVAILABLE: "当前使用外部组件",
        UpdateDisposition.COMPARISON_UNAVAILABLE: "无法比较当前组件版本",
    }[disposition]


def _summary_text(
    *,
    disposition: UpdateDisposition,
    phase: OperationPhase,
    assessment: ComponentUpdateAssessment | None,
    snapshot: OperationSnapshot | None,
    status_text: str,
    requested_version: str | None,
    resolution_pending: bool,
    resolution_error: str | None,
) -> str:
    """Return the compact row summary without discarding diagnostic facts.

    The details dialog still receives every raw field.  This summary deliberately
    prioritizes an active operation or actionable trusted candidate over stable
    local metadata so the row answers "what can I do now?" at a glance.
    """

    if resolution_pending or resolution_error is not None:
        return status_text
    if phase in _BUSY_PHASES or phase in {
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        OperationPhase.FAILED,
        OperationPhase.CANCELLED,
    }:
        return status_text
    if phase is OperationPhase.COMPLETE:
        return "安装完成，正在确认实际生效版本"
    if phase is OperationPhase.READY:
        installed = assessment.installed_version if assessment is not None else None
        available = assessment.available_version if assessment is not None else None
        if requested_version is not None:
            suffix = "已安装" if disposition is UpdateDisposition.UP_TO_DATE else "可安装"
            return f"所选版本 {requested_version} · {suffix}"
        if disposition is UpdateDisposition.UPDATE_AVAILABLE:
            return _version_summary(installed, available, "可用")
        if disposition is UpdateDisposition.UP_TO_DATE:
            return f"当前 {installed} · 已是最新" if installed else "已是最新"
        if disposition is UpdateDisposition.MISSING:
            return "未安装 · 已取得可信安装候选"
        if disposition is UpdateDisposition.REPAIR_NEEDED:
            return "本地安装无效 · 已取得可信修复候选"
        if disposition is UpdateDisposition.EXTERNAL_AVAILABLE:
            return "正在使用外部组件 · 可安装托管副本"
        if disposition is UpdateDisposition.COMPARISON_UNAVAILABLE:
            return (
                "正在使用外部组件 · 可安装托管副本"
                if assessment is not None and assessment.current_is_external
                else "无法比较当前安装 · 可重新安装托管副本"
            )
        return status_text

    installed = assessment.installed_version if assessment is not None else None
    if assessment is not None and assessment.managed_shadowed:
        return "托管副本已安装 · 外部组件仍优先"
    if assessment is not None and assessment.current_is_external:
        return "正在使用外部组件 · 尚未检查更新"
    if disposition is UpdateDisposition.MISSING:
        return "未安装 · 检查后可选择安装"
    if disposition is UpdateDisposition.REPAIR_NEEDED:
        return "本地安装无效 · 检查后可选择修复"
    if disposition is UpdateDisposition.UP_TO_DATE:
        return f"当前 {installed} · 尚未检查更新" if installed else "尚未检查更新"
    if disposition is UpdateDisposition.EXTERNAL_AVAILABLE:
        if assessment is not None and assessment.managed_shadowed:
            return "托管副本已安装 · 外部组件仍优先"
        return "正在使用外部组件 · 尚未检查更新"
    return status_text


def _version_summary(
    installed: str | None,
    available: str | None,
    available_label: str,
) -> str:
    if installed and available:
        return f"当前 {installed} · {available_label} {available}"
    if available:
        return f"{available_label} {available}"
    return "发现可用更新"


def _download_status(
    snapshot: OperationSnapshot | None,
    estimate: TransferEstimate | None,
) -> str:
    if snapshot is None:
        return "正在下载"
    if snapshot.bytes_total is not None and snapshot.bytes_total > 0:
        parts = [
            "正在下载",
            f"{format_bytes(snapshot.bytes_done)} / {format_bytes(snapshot.bytes_total)}",
        ]
    else:
        parts = ["正在下载", f"已完成 {format_bytes(snapshot.bytes_done)}"]
    if estimate is not None and estimate.speed_bps > 0:
        parts.append(format_speed(estimate.speed_bps))
    if estimate is not None and estimate.eta_seconds is not None:
        parts.append(f"预计 {format_eta(estimate.eta_seconds)}")
    return " · ".join(parts)


def _badge_text(
    disposition: UpdateDisposition,
    phase: OperationPhase,
    committing: bool,
) -> str:
    if committing and phase is OperationPhase.INSTALLING:
        return "提交中"
    phase_badges = {
        OperationPhase.QUERYING_UPSTREAM: "检查中",
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT: "等待选择",
        OperationPhase.QUERYING_FALLBACK: "检查中",
        OperationPhase.READY: "已就绪",
        OperationPhase.DOWNLOADING: "下载中",
        OperationPhase.VERIFYING: "校验中",
        OperationPhase.INSTALLING: "安装中",
        OperationPhase.COMPLETE: "已完成",
        OperationPhase.CANCELLING: "取消中",
        OperationPhase.CANCELLED: "已取消",
        OperationPhase.FAILED: "操作失败",
    }
    if phase in phase_badges:
        return phase_badges[phase]
    return {
        UpdateDisposition.UNKNOWN: "尚未检查",
        UpdateDisposition.MISSING: "未安装",
        UpdateDisposition.REPAIR_NEEDED: "需要修复",
        UpdateDisposition.UP_TO_DATE: "已是最新",
        UpdateDisposition.UPDATE_AVAILABLE: "有可用更新",
        UpdateDisposition.EXTERNAL_AVAILABLE: "外部来源",
        UpdateDisposition.COMPARISON_UNAVAILABLE: "无法比较",
    }[disposition]


__all__ = (
    "ComponentUpdateAction",
    "ComponentUpdatePresenter",
    "ComponentUpdateViewState",
)
