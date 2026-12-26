"""Independent, asynchronous API connection check in the settings page."""

from __future__ import annotations

from copy import deepcopy

from PyQt5.QtCore import QThread, QTimer, Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import QLabel
from qfluentwidgets import CheckBox, FluentIcon, PushButton, SettingCard

from core.llm.client import check_api_connection
from core.llm.types import APIConfig, PROVIDER_CODEX_LOCAL, build_backup_config, has_backup_configuration
from core.redaction import redact_text


class _ConnectionCheckWorker(QThread):
    checked = Signal(object)

    def __init__(self, config: APIConfig, parent=None):
        super().__init__(parent)
        self.config = deepcopy(config)

    def run(self) -> None:
        results: list[tuple[str, bool, str]] = []
        endpoints = [("主 API", self.config)]
        if self.config.backup_enabled:
            if has_backup_configuration(self.config):
                endpoints.append(("备用 API", build_backup_config(self.config)))
            else:
                results.append(("备用 API", False, "配置不完整"))
        for label, config in endpoints:
            if not config.is_ready():
                results.append((label, False, "请先填写接口地址和模型"))
                continue
            try:
                check_api_connection(config)
            except Exception as error:
                # Upstream errors may echo Authorization headers. Redact before
                # truncating the message shown next to the masked key field.
                message = redact_text(
                    str(error),
                    extra_secrets=(self.config.api_key, self.config.backup_api_key),
                )
                results.append((label, False, message[:120]))
            else:
                detail = "本机配置已读取（接口与推理未验证）" if config.provider == PROVIDER_CODEX_LOCAL else "模型列表可访问（推理未验证）"
                results.append((label, True, detail))
        self.checked.emit(results)


class ApiConnectionCheckCard(SettingCard):
    """An opt-out for automatic checks and a separate manual check action."""

    config_changed = Signal()

    def __init__(self, config: APIConfig, parent=None):
        super().__init__(
            FluentIcon.CLOUD,
            "接口连接检查",
            "检查模型列表或 Codex 本机配置，不发送推理请求",
            parent,
        )
        self.config = config
        self._worker: _ConnectionCheckWorker | None = None
        self._queued = False
        self._closing = False

        self.status_label = QLabel("尚未检查")
        self.status_label.setMinimumWidth(120)
        self.status_label.setMaximumWidth(320)
        self.auto_check_box = CheckBox("自动检查")
        self.auto_check_box.setChecked(
            bool(getattr(config, "auto_check_connection", True))
        )
        self.check_button = PushButton("立即检查")
        for control in (self.status_label, self.auto_check_box, self.check_button):
            self.hBoxLayout.addWidget(control, 0, Qt.AlignmentFlag.AlignRight)
            self.hBoxLayout.addSpacing(8)

        self.auto_check_box.toggled.connect(self._on_toggle)
        self.check_button.clicked.connect(self.run_check)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(
            message if len(message) <= 42 else message[:41] + "…"
        )
        self.status_label.setToolTip(message)

    def _on_toggle(self, checked: bool) -> None:
        self.config.auto_check_connection = bool(checked)
        self.config_changed.emit()

    def auto_check(self) -> None:
        if self.auto_check_box.isChecked():
            self.run_check()

    def run_check(self) -> None:
        if self._closing:
            return
        if self._worker is not None:
            self._queued = True
            self._set_status("当前检查完成后将重新检查…")
            return
        if not self.config.is_ready() and not self.config.backup_enabled:
            self._set_status("请先填写接口地址和模型")
            return
        self._set_status("正在检查…")
        self.check_button.setEnabled(False)
        worker = _ConnectionCheckWorker(self.config, self)
        self._worker = worker
        worker.checked.connect(self._on_checked)
        worker.finished.connect(self._on_finished)
        worker.start()

    def _on_checked(self, results: object) -> None:
        if self._closing:
            return
        items = results if isinstance(results, list) else []
        summary = "；".join(
            f"{label}：{detail}"
            for label, ok, detail in items
        ) or "未检查"
        self._set_status(summary)

    def _on_finished(self) -> None:
        worker = self.sender()
        if worker is self._worker:
            self._worker = None
        if worker is not None:
            worker.deleteLater()
        if self._closing:
            return
        self.check_button.setEnabled(True)
        if self._queued:
            self._queued = False
            QTimer.singleShot(0, self.run_check)

    def shutdown(self) -> None:
        """Keep the Qt object alive until its request thread has exited."""
        self._closing = True
        self._queued = False
        worker = self._worker
        self._worker = None
        if worker is not None and worker.isRunning():
            worker.wait()
