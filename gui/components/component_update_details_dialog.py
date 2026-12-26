"""Native, read-only details dialog for one component-update card."""

from __future__ import annotations

import json
from collections.abc import Mapping

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import PushButton

from gui.component_update_presenter import ComponentUpdateViewState
from gui.native_title_bar import install_native_title_bar_sync
from gui.transfer_progress import format_bytes
from subforge_app.components import (
    ComponentKind,
    OperationPhase,
    OperationSnapshot,
    ResolvedComponent,
    SourceKind,
)


_KIND_TEXT = {
    ComponentKind.EXECUTABLE: "可执行工具",
    ComponentKind.BUNDLE: "运行组件包",
    ComponentKind.MODEL: "模型",
    ComponentKind.DICTIONARY: "词典",
}

_PHASE_TEXT = {
    "idle": "等待操作",
    "querying_upstream": "检查官方来源",
    "upstream_failed_awaiting_consent": "等待 fallback 选择",
    "querying_fallback": "检查兜底来源",
    "ready": "候选已就绪",
    "downloading": "下载中",
    "verifying": "校验中",
    "installing": "安装中",
    "complete": "完成",
    "cancelling": "取消中",
    "cancelled": "已取消",
    "failed": "失败",
}


class ComponentUpdateDetailsDialog(QDialog):
    """Display presenter and candidate facts without doing any component work."""

    def __init__(
        self,
        state: ComponentUpdateViewState,
        resolved: ResolvedComponent | None = None,
        snapshot: OperationSnapshot | None = None,
        parent=None,
    ) -> None:
        if not isinstance(state, ComponentUpdateViewState):
            raise TypeError("state must be a ComponentUpdateViewState")
        if resolved is not None and not isinstance(resolved, ResolvedComponent):
            raise TypeError("resolved must be a ResolvedComponent or None")
        if snapshot is not None and not isinstance(snapshot, OperationSnapshot):
            raise TypeError("snapshot must be an OperationSnapshot or None")
        super().__init__(parent)
        self.state = state
        self.resolved = resolved
        self.snapshot = snapshot
        self.field_labels: dict[str, QLabel] = {}
        self.artifact_labels: list[QLabel] = []

        self.setWindowTitle(f"{state.name} 组件详情")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setMinimumWidth(520)
        self.resize(720, 620)
        install_native_title_bar_sync(self)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        title = self._read_only_label(self.state.name, strong=True)
        root.addWidget(title)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        content = QWidget(scroll)
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 6, 0)
        body.setSpacing(14)

        facts = QFormLayout()
        facts.setHorizontalSpacing(14)
        facts.setVerticalSpacing(7)
        facts.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        spec = self.resolved.spec if self.resolved is not None else None
        managed = self.resolved.managed_package if self.resolved is not None else None
        candidate = self.snapshot.candidate if self.snapshot is not None else None

        self._add_field(facts, "名称", self.state.name, "name")
        self._add_field(facts, "用途", self.state.description, "description")
        self._add_field(
            facts,
            "类型",
            _KIND_TEXT.get(spec.kind, spec.kind.value) if spec is not None else "-",
            "kind",
        )
        self._add_field(facts, "当前来源", self.state.current_source_text, "source")
        self._add_field(
            facts,
            "当前健康状态",
            self.state.health.value if self.state.health is not None else "-",
            "health",
        )
        self._add_field(facts, "当前路径", self.state.resolution_path or "-", "path")
        self._add_field(facts, "当前版本", self.state.installed_version or "-", "version")
        self._add_field(facts, "托管路径", self.state.managed_path or "-", "managed_path")
        self._add_field(
            facts,
            "托管版本",
            managed.version if managed is not None else "-",
            "managed_version",
        )
        self._add_field(
            facts,
            "托管包身份",
            _identity_summary(managed.package_identity) if managed is not None else "-",
            "managed_identity",
            tooltip=_identity_detail(managed.package_identity) if managed is not None else "",
        )
        self._add_field(
            facts,
            "候选版本",
            candidate.version if candidate is not None else self.state.available_version or "-",
            "candidate_version",
        )
        self._add_field(
            facts,
            "候选来源",
            self.state.candidate_source_text,
            "candidate_source",
        )
        self._add_field(
            facts,
            "总下载大小",
            format_bytes(self.state.total_size) if self.state.total_size > 0 else "-",
            "total_size",
        )
        phase = self.state.operation_phase.value
        self._add_field(facts, "操作阶段", _PHASE_TEXT.get(phase, phase), "phase")
        self._add_field(
            facts,
            "操作 ID",
            self.state.operation_id or "-",
            "operation_id",
        )
        self._add_field(
            facts,
            "正在提交",
            "是" if self.state.committing else "否",
            "committing",
        )
        self._add_field(
            facts,
            "可取消",
            "是" if self.state.cancellable else "否",
            "cancellable",
        )
        body.addLayout(facts)

        artifact_title = self._read_only_label("候选制品", strong=True)
        body.addWidget(artifact_title)
        if candidate is None:
            body.addWidget(self._read_only_label("尚无候选制品"))
        else:
            for index, artifact in enumerate(candidate.artifacts, start=1):
                digest = _short_hash(artifact.sha256)
                text = (
                    f"{index}. {artifact.filename} · {format_bytes(artifact.size)} · "
                    f"{artifact.source_type}\nSHA-256：{digest}\nURL：{artifact.url}"
                )
                label = self._read_only_label(text)
                label.setToolTip(
                    f"SHA-256：{artifact.sha256}\nURL：{artifact.url}"
                )
                self.artifact_labels.append(label)
                body.addWidget(label)

        license_title = self._read_only_label("许可", strong=True)
        body.addWidget(license_title)
        if candidate is not None and candidate.license is not None:
            license_text = f"{candidate.license.name}\n{candidate.license.url}"
        else:
            license_text = "未提供许可信息"
        self.license_label = self._read_only_label(license_text)
        body.addWidget(self.license_label)

        if (
            candidate is not None and candidate.source_kind is SourceKind.FALLBACK
        ) or self.state.operation_phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT:
            self.fallback_label = self._read_only_label(
                "此候选来自随程序发布的本地兜底清单。使用兜底来源需要对每次操作"
                "逐次明确同意，本次选择不会被永久记忆。"
            )
            self.fallback_label.setObjectName("componentFallbackExplanation")
            body.addWidget(self.fallback_label)
        else:
            self.fallback_label = self._read_only_label("")
            self.fallback_label.hide()
            body.addWidget(self.fallback_label)

        error_title = self._read_only_label("完整错误", strong=True)
        body.addWidget(error_title)
        self.error_label = self._read_only_label(self.state.error_details or "无")
        self.error_label.setObjectName("componentUpdateErrorDetails")
        body.addWidget(self.error_label)
        body.addStretch(1)

        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close_button = PushButton("关闭", self)
        close_button.clicked.connect(self.accept)
        buttons.addWidget(close_button)
        root.addLayout(buttons)

    def _add_field(
        self,
        layout: QFormLayout,
        title: str,
        value: str,
        key: str,
        *,
        tooltip: str | None = None,
    ) -> None:
        caption = self._read_only_label(title)
        caption.setProperty("muted", True)
        caption.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        label = self._read_only_label(value)
        label.setToolTip(tooltip if tooltip is not None else (value if value != "-" else ""))
        self.field_labels[key] = label
        layout.addRow(caption, label)

    @staticmethod
    def _read_only_label(text: str, *, strong: bool = False) -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if strong:
            label.setStyleSheet("font-weight: 600;")
        return label


def _short_hash(value: str) -> str:
    return value if len(value) <= 16 else f"{value[:12]}…{value[-4:]}"


def _identity_summary(value: Mapping[str, object] | None) -> str:
    if not value:
        return "-"
    artifacts = value.get("artifacts")
    if not isinstance(artifacts, (list, tuple)):
        return "已验证"
    summaries = []
    for artifact in artifacts:
        if not isinstance(artifact, Mapping):
            continue
        filename = str(artifact.get("filename") or "?")
        digest = str(artifact.get("sha256") or "")
        summaries.append(f"{filename}: {_short_hash(digest)}")
    return "；".join(summaries) or "已验证"


def _identity_detail(value: Mapping[str, object] | None) -> str:
    if not value:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


__all__ = ("ComponentUpdateDetailsDialog",)
