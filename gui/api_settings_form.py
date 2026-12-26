"""主 / 备用 API 的就地编辑表单。

这些字段原先关在一个模态对话框（`SettingsDialog`）里，设置页上只留「Provider /
模型 / 备用 API」三行只读摘要和一个「API 设置...」按钮——同一件事的入口被劈成
两半，要改个模型名得先开窗再关窗。现在直接内联进设置页，改完即写回 APIConfig。

保存策略是「编辑完成即生效」：文本框用 editingFinished，下拉框和数值框用各自的
change 信号，统一走 `_apply`，由外部接 `config_changed` 决定何时落盘。
"""

from __future__ import annotations

import logging

from PyQt5.QtCore import QThread, pyqtSignal as Signal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import (
    CheckBox,
    ComboBox,
    DoubleSpinBox,
    EditableComboBox,
    FluentIcon,
    LineEdit,
    PasswordLineEdit,
    PushButton,
    SettingCardGroup,
    SpinBox,
)

from core.llm import LLMClient
from core.llm.types import (
    APIConfig,
    OPENAI_COMPATIBLE_PROVIDERS,
    PROVIDER_CODEX_LOCAL,
    PROVIDER_OPENCODE_LOCAL,
    LOCAL_CLI_PROVIDERS,
    PROVIDER_DEFAULTS,
    PROVIDER_OPENAI_COMPATIBLE,
    REQUEST_ENDPOINT_CHAT,
    REQUEST_ENDPOINT_EXACT,
    REQUEST_ENDPOINT_RESPONSES,
    resolved_backup_provider,
)
from core.redaction import redact_text
from gui.api_connection_check import ApiConnectionCheckCard
from gui.setting_cards import setting_card

logger = logging.getLogger(__name__)

_GENERIC_REASONING_CHOICES = ["none", "low", "medium", "high"]
_CODEX_REASONING_FALLBACK = ["low", "medium", "high", "xhigh", "max", "ultra"]
_ENDPOINT_LABELS = {
    REQUEST_ENDPOINT_CHAT: "自动补充 /v1/chat/completions",
    REQUEST_ENDPOINT_RESPONSES: "自动补充 /v1/responses",
    REQUEST_ENDPOINT_EXACT: "直接使用填写地址",
}
_ENDPOINT_VALUES = {label: value for value, label in _ENDPOINT_LABELS.items()}


class FetchModelsWorker(QThread):
    """后台拉取 `{base_url}/models`，避免网络往返卡住 UI 线程。"""

    finished_fetch = Signal(list)
    catalog_fetched = Signal(object)
    error = Signal(str)

    def __init__(self, api_config: APIConfig, timeout: int = 10, parent=None):
        super().__init__(parent)
        self.api_config = api_config
        self.timeout = timeout
        self._client = LLMClient(api_config)

    def cancel(self) -> None:
        """Best-effort cancellation for an in-flight `/models` request."""
        cancel = getattr(self._client, "cancel", None)
        if callable(cancel):
            cancel()

    def run(self):
        try:
            logger.info(
                "[api_settings_form:FetchModelsWorker] 拉取模型列表 | base_url=%s",
                # 反代地址里内嵌 http://user:pass@host 的凭据形态并不罕见。
                redact_text(self.api_config.base_url),
            )
            catalog_method = getattr(self._client, "list_model_catalog", None)
            if callable(catalog_method):
                catalog = catalog_method(timeout=self.timeout)
                ids = [entry.model for entry in catalog]
                catalog_by_id = {entry.model: entry for entry in catalog}
            else:  # compatibility with simple HTTP-client test doubles
                ids = self._client.list_models(timeout=self.timeout)
                catalog_by_id = {}
            self.catalog_fetched.emit(catalog_by_id)
            logger.info(
                "[api_settings_form:FetchModelsWorker] 提取到 %d 个模型 id", len(ids)
            )
            self.finished_fetch.emit(ids)
        except Exception as e:
            message = self._safe_message(e)
            logger.info("[api_settings_form:FetchModelsWorker] 拉取失败: %s", message)
            self.error.emit(message)
        finally:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()

    def _safe_message(self, error: BaseException) -> str:
        """脱敏后再截断。

        `LLMClient` 把上游响应体前 200 字符原样拼进 `APIError`，而 one-api /
        new-api / LiteLLM / 自建反代在鉴权失败时普遍把收到的 `Authorization`
        头回显在响应体里。这个字符串同时走两条路：`logger.info` 落进默认开启的
        DEBUG RotatingFileHandler（写盘、轮转、用户排查问题时会整份发出去），
        以及状态标签上的明文 QLabel——就在那个用 `PasswordLineEdit` 遮罩同一个
        值的输入框旁边。

        先脱敏再截断，顺序不能反：先截断会把密钥切成半截仍然可读的形态，
        并且可能把 `Bearer ` 前缀切掉，让通用形态匹配失效。传入本次真正使用的
        两把密钥，不依赖正则去猜密钥长什么样。
        """
        message = redact_text(
            str(error),
            extra_secrets=(
                self.api_config.api_key,
                self.api_config.backup_api_key,
            ),
        )
        return message[:120] if len(message) > 120 else message


def _fit_button(button: PushButton, extra: int = 40) -> PushButton:
    """把按钮的最小宽度钉在「文字实宽 + 内边距」上。

    qfluentwidgets 的按钮样式表把 min-width 压得很小，放进带 stretch 的
    QHBoxLayout 里会被旁边的输入框挤到比文字还窄——Qt 此时既不省略也不换行，
    直接让字重叠成一团。

    必须在控件显示之后再算：构造期 `fontMetrics()` 拿的是默认屏幕的 DPI，
    窗口落到缩放比例不同的显示器上时，中文实际画出来会比那时算的宽一截，
    于是按钮又被撑爆。调用点见 `_ModelPicker.showEvent`。
    """
    button.setMinimumWidth(button.fontMetrics().horizontalAdvance(button.text()) + extra)
    return button


def _status_color(kind: str) -> str:
    """按当前主题返回状态文字颜色，深色下不至于读不清。"""
    try:
        from qfluentwidgets import isDarkTheme

        dark = isDarkTheme()
    except Exception:
        dark = False
    return {
        "error": "#ff6b6b" if dark else "#d9534f",
        "ok": "#4ade80" if dark else "#28a745",
        "busy": "#62a9e8" if dark else "#0078d4",
    }.get(kind, "#9e9e9e" if dark else "#888888")


class _ModelPicker(QWidget):
    """模型下拉框 + 拉取 / 添加 / 删除 / 清空按钮 + 状态行。

    主 API 和备用 API 需要完全一样的一套控件，抽出来免得两边各写一遍、再各自
    长歪一点。
    """

    changed = Signal()
    #: 清空列表后通知同一表单中的另一个选择器同步移除它们。
    models_cleared = Signal(object)

    def __init__(self, custom_models: set[str], parent=None):
        super().__init__(parent)
        self._custom_models = custom_models
        self._worker: FetchModelsWorker | None = None
        self._status_kind = "info"
        self._base_url_provider = lambda: ""
        self._api_key_provider = lambda: ""
        self._provider_name_provider = lambda: ""
        self._codex_cli_path_provider = lambda: ""
        self._opencode_cli_path_provider = lambda: ""
        self.catalog: dict[str, object] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # 下拉框独占一行。它和两个按钮挤在同一行时，带 stretch 的下拉框会把按钮
        # 压到比文字还窄，中文直接叠成一团；分行之后按钮各自按 sizeHint 排开。
        self.combo = EditableComboBox()
        self.combo.setPlaceholderText("选择或输入模型名")
        self.combo.setMinimumWidth(200)
        layout.addWidget(self.combo)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        self.fetch_button = PushButton("从服务器拉取")
        self.fetch_button.clicked.connect(self._on_fetch)
        row.addWidget(self.fetch_button)

        self.delete_button = PushButton("移出列表")
        self.delete_button.clicked.connect(self._on_delete)
        row.addWidget(self.delete_button)

        self.clear_button = PushButton("移除所有")
        self.clear_button.clicked.connect(self._on_delete_all)
        row.addWidget(self.clear_button)
        layout.addLayout(row)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.custom_input = LineEdit()
        self.custom_input.setPlaceholderText("添加模型名")
        self.custom_input.returnPressed.connect(self._on_add)
        add_row.addWidget(self.custom_input, 1)
        self.add_button = PushButton("添加")
        self.add_button.clicked.connect(self._on_add)
        add_row.addWidget(self.add_button)
        layout.addLayout(add_row)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.status_label)

        self.combo.currentTextChanged.connect(lambda *_: self.changed.emit())

    def showEvent(self, event) -> None:
        """真正落到屏幕上之后再量文字宽度，见 `_fit_button` 的说明。"""
        super().showEvent(event)
        for button in (
            self.fetch_button,
            self.delete_button,
            self.clear_button,
            self.add_button,
        ):
            _fit_button(button)

    def bind_endpoint(
        self,
        base_url_provider,
        api_key_provider,
        provider_name_provider=None,
        codex_cli_path_provider=None,
        opencode_cli_path_provider=None,
    ) -> None:
        """告诉「拉取」按钮该向哪个地址、用哪个密钥、以哪个 provider 身份发请求。

        provider 名要一起带上，否则拉模型列表这条路径拿不到 provider 专属请求头，
        和翻译时真正发出的请求不是同一套（比如 OpenCode Zen 的 UA）。
        """
        self._base_url_provider = base_url_provider
        self._api_key_provider = api_key_provider
        if provider_name_provider is not None:
            self._provider_name_provider = provider_name_provider
        if codex_cli_path_provider is not None:
            self._codex_cli_path_provider = codex_cli_path_provider
        if opencode_cli_path_provider is not None:
            self._opencode_cli_path_provider = opencode_cli_path_provider

    def populate(self, current_model: str) -> None:
        self.combo.blockSignals(True)
        self.combo.clear()
        for model in sorted(self._custom_models):
            if model:
                self.combo.addItem(model)
        if current_model:
            index = self.combo.findText(current_model)
            if index >= 0:
                self.combo.setCurrentIndex(index)
            else:
                self.combo.setText(current_model)
        elif self._provider_name_provider() == PROVIDER_CODEX_LOCAL:
            self.combo.setText("")
        else:
            self.combo.setCurrentIndex(0)
        self.combo.blockSignals(False)

    def current_model(self) -> str:
        return self.combo.currentText().strip()

    def set_enabled(self, enabled: bool) -> None:
        for widget in (
            self.combo,
            self.fetch_button,
            self.delete_button,
            self.clear_button,
            self.custom_input,
            self.add_button,
        ):
            widget.setEnabled(enabled)

    def refresh_status_color(self) -> None:
        self.status_label.setStyleSheet(
            f"color: {_status_color(self._status_kind)}; font-size: 11px;"
        )

    def _set_status(self, text: str, kind: str = "info") -> None:
        self._status_kind = kind
        self.status_label.setText(text)
        self.refresh_status_color()

    def _on_fetch(self) -> None:
        base_url = self._base_url_provider().strip()
        provider = self._provider_name_provider().strip() or PROVIDER_OPENAI_COMPATIBLE
        if not base_url and provider not in LOCAL_CLI_PROVIDERS:
            self._set_status("请先填写接口地址", "error")
            return
        if self._worker is not None and self._worker.isRunning():
            return
        # 上一次拉取的 worker 是本控件的 Qt 子对象：Python 侧引用被覆盖并不会让
        # C++ 侧消失，而它随身带着一份含明文密钥的 `APIConfig`。反复拉取会一次
        # 攒一个，直到整个设置页销毁。
        self._release_worker()
        self._set_status("正在拉取模型列表...", "busy")
        self.fetch_button.setEnabled(False)
        self._worker = FetchModelsWorker(
            APIConfig(
                provider=provider,
                base_url=base_url,
                api_key=self._api_key_provider().strip(),
                codex_cli_path=self._codex_cli_path_provider().strip(),
                opencode_cli_path=self._opencode_cli_path_provider().strip(),
                model="configured",
            ),
            timeout=30 if provider == PROVIDER_OPENCODE_LOCAL else 10,
            parent=self,
        )
        self._worker.finished_fetch.connect(self._on_fetch_done)
        self._worker.catalog_fetched.connect(self._on_catalog_fetched)
        self._worker.error.connect(self._on_fetch_error)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

    def _on_worker_finished(self) -> None:
        """线程跑完就把它交还给事件循环销毁，不留残骸。

        先解引用再 `deleteLater()`：`shutdown()` 靠 `self._worker is None` 判断
        「没有在途拉取」，留着一个已排队销毁的对象只会让它去 `isRunning()` 一个
        随时可能失效的 C++ 对象。
        """
        worker = self.sender()
        if worker is None:
            return
        if worker is self._worker:
            self._worker = None
        worker.deleteLater()

    def _release_worker(self) -> None:
        """丢弃一个已经跑完、但事件循环还没来得及回收的 worker。"""
        worker = self._worker
        if worker is None or worker.isRunning():
            return
        self._worker = None
        worker.deleteLater()

    def shutdown(self) -> None:
        """退出前处理掉在途的拉取线程。宿主控件被析构之前必须调用。"""
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        # 控件即将消失，回调没有意义，还会碰到已析构的 Qt 对象。
        for signal, slot in (
            (worker.finished_fetch, self._on_fetch_done),
            (worker.error, self._on_fetch_error),
            # 控件正在消失，销毁的时机由调用方掌握；这里再排一次 deleteLater
            # 只会让下面的 `wait()` 对着一个可能已失效的对象。
            (worker.finished, self._on_worker_finished),
        ):
            try:
                signal.disconnect(slot)
            except TypeError:
                pass
        if not worker.isRunning():
            return
        # `requests` 不保证关闭 Session 一定能立刻打断所有平台上的阻塞读取，
        # 因此 cancel 之后仍必须 wait。把运行中的 QThread 摘成全局孤儿并不能保证
        # 安全：解释器退出时全局引用同样会释放，仍会触发 Qt 的 qFatal。
        worker.cancel()
        worker.wait()

    def _on_fetch_done(self, ids: list) -> None:
        self.fetch_button.setEnabled(True)
        if not ids:
            self._set_status("服务器返回了空模型列表", "error")
            return
        existing = {self.combo.itemText(i) for i in range(self.combo.count())}
        follow_codex = self._provider_name_provider() == PROVIDER_CODEX_LOCAL and not self.current_model()
        was_blocked = self.combo.blockSignals(True) if follow_codex else None
        added = 0
        for model_id in ids:
            if model_id and model_id not in existing:
                self.combo.addItem(model_id)
                existing.add(model_id)
                self._custom_models.add(model_id)
                added += 1
        if follow_codex:
            self.combo.setText("")
            self.combo.blockSignals(was_blocked)
        if added:
            self._set_status(f"新增 {added} 个模型（服务器共 {len(ids)} 个）", "ok")
            self.changed.emit()
        else:
            self._set_status(f"列表里已经都有了（服务器共 {len(ids)} 个）")

    def _on_catalog_fetched(self, catalog: object) -> None:
        self.catalog = dict(catalog) if isinstance(catalog, dict) else {}
        self.catalog_fetched.emit(self.catalog)

    catalog_fetched = Signal(object)

    def _on_fetch_error(self, message: str) -> None:
        self.fetch_button.setEnabled(True)
        self._set_status(f"拉取失败: {message}", "error")

    def _on_add(self) -> None:
        text = self.custom_input.text().strip()
        if not text:
            self._set_status("请先输入模型名", "error")
            return
        if self.combo.findText(text) >= 0:
            self._set_status(f"列表里已经有 {text} 了")
            return
        self.combo.addItem(text)
        self._custom_models.add(text)
        self.custom_input.clear()
        self._set_status(f"已添加 {text}", "ok")
        self.changed.emit()

    def _on_delete(self) -> None:
        index = self.combo.currentIndex()
        if index < 0:
            return
        text = self.combo.itemText(index)
        if text == "":
            self._set_status("空白项不可删除")
            return
        self.combo.removeItem(index)
        self._custom_models.discard(text)
        self._set_status(f"已删除模型 {text}", "ok")
        self.changed.emit()

    def _remove_model_items(self, models: set[str]) -> None:
        """从可见下拉框移除给定的模型名。"""
        if not models:
            return
        self.combo.blockSignals(True)
        for index in range(self.combo.count() - 1, -1, -1):
            if self.combo.itemText(index) in models:
                self.combo.removeItem(index)
        self.combo.blockSignals(False)

    def _on_delete_all(self) -> None:
        """清空持久化的模型列表。"""
        models = set(self._custom_models)
        if not models:
            self._set_status("列表中没有可移除的模型")
            return
        self._custom_models.clear()
        self._remove_model_items(models)
        self._set_status(f"已移除 {len(models)} 个模型", "ok")
        # 主、备用模型共用一个模型列表，两个可见下拉框也必须同步。
        # 先同步，再发 changed，确保一次配置落盘包含两个选择器的新状态。
        self.models_cleared.emit(models)
        self.changed.emit()


class ApiSettingsForm(QWidget):
    """把一个 `APIConfig` 完整暴露成可编辑的设置卡。"""

    #: 任何字段改动后发出；由外部决定何时 `APIConfig.save()`。
    config_changed = Signal()

    def __init__(self, config: APIConfig, parent=None):
        super().__init__(parent)
        self.config = config
        self._custom_models = set(config.custom_models or [])
        self._loading = False
        self._backup_provider_explicit = bool(config.backup_provider)
        self._codex_catalogs: dict[str, dict[str, object]] = {"main": {}, "backup": {}}
        self._provider_reasoning: dict[str, tuple[bool, str]] = {}
        self._provider_api_keys: dict[str, str] = dict(config.provider_api_keys or {})
        self._backup_provider_api_keys: dict[str, str] = dict(
            config.backup_provider_api_keys or {}
        )
        self._backup_provider_base_urls: dict[str, str] = dict(
            config.backup_provider_base_urls or {}
        )
        self._current_provider = ""
        self._current_backup_provider = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        self._main_group = self._build_main_group()
        layout.addWidget(self._main_group)
        layout.addWidget(self._build_backup_group())

        self._load()
        self._connect()

    # -------------------------------------------------------------- 构建

    def _build_main_group(self) -> SettingCardGroup:
        group = SettingCardGroup("主 API")

        self.provider_combo = ComboBox()
        self.provider_combo.addItems(list(PROVIDER_DEFAULTS.keys()))
        self.provider_combo.setToolTip(
            "LM Studio、OpenCode Zen、NVIDIA NIM 自动填好地址；OpenCode (local) / Codex 使用本机 CLI"
        )
        self.provider_combo.setFixedWidth(max(200, self.provider_combo.fontMetrics().horizontalAdvance(PROVIDER_CODEX_LOCAL) + 48))
        group.addSettingCard(
            setting_card(
                FluentIcon.CLOUD,
                "服务商",
                "",
                self.provider_combo,
            )
        )

        self.base_url_edit = LineEdit()
        self.base_url_edit.setPlaceholderText("https://api.openai.com/v1")
        self.base_url_card = setting_card(
                FluentIcon.GLOBE,
                "接口地址",
                "直接使用端点时，填写完整请求地址",
                self.base_url_edit,
                width=280,
            )
        group.addSettingCard(self.base_url_card)

        self.request_endpoint_combo = ComboBox()
        self.request_endpoint_combo.addItems(list(_ENDPOINT_LABELS.values()))
        self.request_endpoint_card = setting_card(
            FluentIcon.LINK,
            "请求端点",
            "已有 /v1 时不会重复补充",
            self.request_endpoint_combo,
            width=280,
        )
        group.addSettingCard(self.request_endpoint_card)

        self.api_key_edit = PasswordLineEdit()
        self.api_key_edit.setPlaceholderText("sk-...")
        self.api_key_card = setting_card(
                FluentIcon.FINGERPRINT,
                "API 密钥",
                "密钥以明文保存在本机",
                self.api_key_edit,
                width=280,
            )
        group.addSettingCard(self.api_key_card)

        self.model_picker = _ModelPicker(self._custom_models)
        self.model_picker.bind_endpoint(
            lambda: self.base_url_edit.text(),
            lambda: self.api_key_edit.text(),
            lambda: self.provider_combo.currentText(),
            lambda: self.codex_cli_path_edit.text(),
            lambda: self.opencode_cli_path_edit.text(),
        )
        group.addSettingCard(
            setting_card(
                FluentIcon.ROBOT,
                "翻译使用的模型",
                "",
                self.model_picker,
                width=520,
            )
        )

        self.codex_cli_path_edit = LineEdit()
        self.codex_cli_path_edit.setPlaceholderText(
            "留空时查找 PATH 或 Codex 默认安装目录中的 codex.exe"
        )
        self.codex_cli_path_edit.setToolTip(
            "使用 Codex / CC Switch 当前提供商、接口和认证；切换后下次请求生效。模型留空跟随 Codex 配置，填写则覆盖。"
        )
        self.codex_cli_card = setting_card(
            FluentIcon.DEVELOPER_TOOLS,
            "Codex CLI 路径",
            "使用 Codex / CC Switch 当前配置；模型留空跟随配置",
            self.codex_cli_path_edit,
            width=360,
        )
        group.addSettingCard(self.codex_cli_card)

        self.opencode_cli_path_edit = LineEdit()
        self.opencode_cli_path_edit.setPlaceholderText(
            "留空时优先使用项目本机组件，再查找 PATH"
        )
        self.opencode_cli_path_edit.setToolTip(
            "先在“工具与组件 → 外部工具”安装或检查官方 v2 CLI。默认 opencode/big-pickle；"
            "免费状态和可用性可能变化。模型目录不代表全部免费。"
        )
        self.opencode_cli_card = setting_card(
            FluentIcon.DEVELOPER_TOOLS,
            "OpenCode CLI 路径",
            "使用官方 v2 CLI；免费状态可能变化",
            self.opencode_cli_path_edit,
            width=360,
        )
        group.addSettingCard(self.opencode_cli_card)

        self.connection_check_card = ApiConnectionCheckCard(self.config)
        group.addSettingCard(self.connection_check_card)

        self.temperature_spin = DoubleSpinBox()
        self.temperature_spin.setRange(0.0, 2.0)
        self.temperature_spin.setSingleStep(0.1)
        self.temperature_spin.setDecimals(2)
        self.temperature_card = setting_card(
                FluentIcon.SPEED_HIGH,
                "采样温度",
                "字幕翻译建议 0.0–0.5",
                self.temperature_spin,
                width=150,
            )
        group.addSettingCard(self.temperature_card)

        self.timeout_spin = SpinBox()
        self.timeout_spin.setRange(20, 1800)
        self.timeout_spin.setSuffix(" 秒")
        group.addSettingCard(
            setting_card(
                FluentIcon.STOP_WATCH,
                "单次请求超时",
                "超时视为失败；慢模型可适当延长",
                self.timeout_spin,
                width=150,
            )
        )

        self.try_schema_chk = CheckBox("尝试使用")
        self.schema_card = setting_card(
            FluentIcon.CODE,
            "严格匹配字幕格式",
            "接口不支持时回退普通 JSON",
            self.try_schema_chk,
        )
        group.addSettingCard(self.schema_card)

        self.try_reasoning_chk = CheckBox("尝试使用")
        self.reasoning_effort_combo = ComboBox()
        self.reasoning_effort_combo.addItems(_GENERIC_REASONING_CHOICES)
        self.reasoning_effort_combo.setCurrentText("medium")
        self.reasoning_card = setting_card(
            FluentIcon.DEVELOPER_TOOLS,
            "模型思考强度",
            "部分模型支持；高强度增加耗时或用量",
            self.try_reasoning_chk,
            self.reasoning_effort_combo,
        )
        self.reasoning_effort_combo.setFixedWidth(110)
        self.reasoning_card.setToolTip(
            "Codex 官方目录模型默认 low；自定义模型跟随本机配置。启用后覆盖思考强度。"
        )
        group.addSettingCard(self.reasoning_card)

        return group

    def _build_backup_group(self) -> SettingCardGroup:
        group = SettingCardGroup("备用 API")

        self.backup_provider_combo = ComboBox()
        self.backup_provider_combo.addItems(list(PROVIDER_DEFAULTS.keys()))
        self.backup_provider_combo.setFixedWidth(max(200, self.backup_provider_combo.fontMetrics().horizontalAdvance(PROVIDER_CODEX_LOCAL) + 48))
        group.addSettingCard(
            setting_card(
                FluentIcon.SYNC,
                "备用服务商",
                "默认跟随主服务商，可单独选择",
                self.backup_provider_combo,
            )
        )

        self.backup_enabled_chk = CheckBox("启用")
        group.addSettingCard(
            setting_card(
                FluentIcon.SYNC,
                "主 API 不可用时自动切换",
                "重试失败后切换；凭据或请求错误除外",
                self.backup_enabled_chk,
            )
        )

        self.backup_base_url_edit = LineEdit()
        self.backup_base_url_edit.setPlaceholderText("https://api.example.com/v1")
        self.backup_base_url_card = setting_card(
                FluentIcon.GLOBE,
                "备用接口地址",
                "直接使用端点时，填写完整请求地址",
                self.backup_base_url_edit,
                width=280,
            )
        group.addSettingCard(self.backup_base_url_card)

        self.backup_request_endpoint_combo = ComboBox()
        self.backup_request_endpoint_combo.addItems(list(_ENDPOINT_LABELS.values()))
        self.backup_request_endpoint_card = setting_card(
            FluentIcon.LINK,
            "备用请求端点",
            "",
            self.backup_request_endpoint_combo,
            width=280,
        )
        group.addSettingCard(self.backup_request_endpoint_card)

        self.backup_api_key_edit = PasswordLineEdit()
        self.backup_api_key_edit.setPlaceholderText("sk-...")
        self.backup_api_key_card = setting_card(
                FluentIcon.FINGERPRINT,
                "备用 API 密钥",
                "无需密钥时可留空",
                self.backup_api_key_edit,
                width=280,
            )
        group.addSettingCard(self.backup_api_key_card)

        self.backup_model_picker = _ModelPicker(self._custom_models)
        self.backup_model_picker.bind_endpoint(
            lambda: self.backup_base_url_edit.text(),
            lambda: self.backup_api_key_edit.text(),
            lambda: self.backup_provider_combo.currentText(),
            lambda: self.codex_cli_path_edit.text(),
            lambda: self.opencode_cli_path_edit.text(),
        )
        group.addSettingCard(
            setting_card(
                FluentIcon.ROBOT,
                "备用模型",
                "共用主接口的温度、超时与输出格式",
                self.backup_model_picker,
                width=520,
            )
        )

        return group

    # -------------------------------------------------------------- 读写

    def _load(self) -> None:
        self._loading = True
        if self.config.provider in LOCAL_CLI_PROVIDERS:
            if not self.config.model:
                self.config.model = PROVIDER_DEFAULTS[self.config.provider]["model"]
        if self.config.provider == PROVIDER_CODEX_LOCAL:
            if not self.config.try_reasoning_effort:
                self.config.reasoning_effort = "low"
        self.provider_combo.setCurrentText(self.config.provider)
        self.base_url_edit.setText(self.config.base_url)
        self.request_endpoint_combo.setCurrentText(
            _ENDPOINT_LABELS.get(self.config.request_endpoint, _ENDPOINT_LABELS[REQUEST_ENDPOINT_CHAT])
        )
        self.api_key_edit.setText(self.config.api_key)
        self.model_picker.populate(
            self.config.model
            or PROVIDER_DEFAULTS.get(self.config.provider, {}).get("model", "")
        )
        self.codex_cli_path_edit.setText(self.config.codex_cli_path)
        self.opencode_cli_path_edit.setText(self.config.opencode_cli_path)
        self.temperature_spin.setValue(self.config.temperature)
        self.timeout_spin.setValue(self.config.timeout)
        self.try_schema_chk.setChecked(self.config.try_schema_in_compatible)
        self.try_reasoning_chk.setChecked(self.config.try_reasoning_effort)
        effort = self.config.reasoning_effort or "medium"
        if self.reasoning_effort_combo.findText(effort) >= 0:
            self.reasoning_effort_combo.setCurrentText(effort)
        self.backup_enabled_chk.setChecked(self.config.backup_enabled)
        self.backup_provider_combo.setCurrentText(resolved_backup_provider(self.config))
        self.backup_base_url_edit.setText(self.config.backup_base_url)
        self.backup_request_endpoint_combo.setCurrentText(
            _ENDPOINT_LABELS.get(self.config.backup_request_endpoint, _ENDPOINT_LABELS[REQUEST_ENDPOINT_CHAT])
        )
        self.backup_api_key_edit.setText(self.config.backup_api_key)
        self.backup_model_picker.populate(
            self.config.backup_model
            or PROVIDER_DEFAULTS.get(
                resolved_backup_provider(self.config), {}
            ).get("model", "")
        )
        self._current_provider = self.provider_combo.currentText()
        self._provider_reasoning[self._current_provider] = (
            self.config.try_reasoning_effort,
            self.config.reasoning_effort,
        )
        self._provider_api_keys[self._current_provider] = self.config.api_key
        self._current_backup_provider = self.backup_provider_combo.currentText()
        self._backup_provider_api_keys[self._current_backup_provider] = (
            self.config.backup_api_key
        )
        self._backup_provider_base_urls[self._current_backup_provider] = (
            self.config.backup_base_url
        )
        self._loading = False
        self._sync_compatible_controls()
        self._sync_backup_controls()

    def _connect(self) -> None:
        self.provider_combo.currentTextChanged.connect(self._on_provider_changed)
        self.backup_provider_combo.currentTextChanged.connect(
            self._on_backup_provider_changed
        )
        self.request_endpoint_combo.currentTextChanged.connect(self._apply)
        self.backup_request_endpoint_combo.currentTextChanged.connect(self._apply)
        for edit in (
            self.base_url_edit,
            self.api_key_edit,
            self.codex_cli_path_edit,
            self.opencode_cli_path_edit,
            self.backup_base_url_edit,
            self.backup_api_key_edit,
        ):
            edit.editingFinished.connect(self._apply)
        self.model_picker.changed.connect(self._apply)
        self.backup_model_picker.changed.connect(self._apply)
        self.model_picker.changed.connect(self._on_primary_model_changed)
        self.backup_model_picker.changed.connect(self._on_primary_model_changed)
        self.model_picker.catalog_fetched.connect(
            lambda catalog: self._on_catalog_fetched("main", catalog)
        )
        self.backup_model_picker.catalog_fetched.connect(
            lambda catalog: self._on_catalog_fetched("backup", catalog)
        )
        self.model_picker.models_cleared.connect(self._sync_cleared_models)
        self.backup_model_picker.models_cleared.connect(self._sync_cleared_models)
        self.temperature_spin.valueChanged.connect(self._apply)
        self.timeout_spin.valueChanged.connect(self._apply)
        self.try_schema_chk.toggled.connect(self._apply)
        self.try_reasoning_chk.toggled.connect(self._on_reasoning_toggled)
        self.reasoning_effort_combo.currentTextChanged.connect(self._apply)
        self.backup_enabled_chk.toggled.connect(self._on_backup_toggled)

    def _sync_cleared_models(self, models: set[str]) -> None:
        """让没有被点击的那个模型选择器也立刻反映「移除所有」。"""
        source = self.sender()
        for picker in (self.model_picker, self.backup_model_picker):
            if picker is not source:
                picker._remove_model_items(models)

    def shutdown(self) -> None:
        """主窗口关闭前调用：不让在途的模型拉取线程活到控件树析构。"""
        for picker in (self.model_picker, self.backup_model_picker):
            picker.shutdown()
        self.connection_check_card.shutdown()

    def _apply(self, *_args) -> None:
        if self._loading:
            return
        self.config.provider = self.provider_combo.currentText()
        self.config.base_url = self.base_url_edit.text().strip()
        self.config.request_endpoint = _ENDPOINT_VALUES[
            self.request_endpoint_combo.currentText()
        ]
        self.config.api_key = self.api_key_edit.text().strip()
        self._provider_api_keys[self.config.provider] = self.config.api_key
        self.config.provider_api_keys = dict(self._provider_api_keys)
        self.config.model = self.model_picker.current_model()
        self.config.codex_cli_path = self.codex_cli_path_edit.text().strip()
        self.config.opencode_cli_path = self.opencode_cli_path_edit.text().strip()
        self.config.temperature = self.temperature_spin.value()
        self.config.timeout = self.timeout_spin.value()
        self.config.try_schema_in_compatible = self.try_schema_chk.isChecked()
        self.config.try_reasoning_effort = self.try_reasoning_chk.isChecked()
        self.config.reasoning_effort = self.reasoning_effort_combo.currentText()
        self._provider_reasoning[self.config.provider] = (
            self.config.try_reasoning_effort,
            self.config.reasoning_effort,
        )
        self.config.custom_models = sorted(self._custom_models)
        self.config.backup_enabled = self.backup_enabled_chk.isChecked()
        self.config.backup_provider = (
            self.backup_provider_combo.currentText()
            if self._backup_provider_explicit
            else ""
        )
        self.config.backup_base_url = self.backup_base_url_edit.text().strip()
        self.config.backup_request_endpoint = _ENDPOINT_VALUES[
            self.backup_request_endpoint_combo.currentText()
        ]
        self.config.backup_api_key = self.backup_api_key_edit.text().strip()
        active_backup_provider = self.backup_provider_combo.currentText()
        self._backup_provider_api_keys[active_backup_provider] = self.config.backup_api_key
        self._backup_provider_base_urls[active_backup_provider] = (
            self.config.backup_base_url
        )
        self.config.backup_provider_api_keys = dict(self._backup_provider_api_keys)
        self.config.backup_provider_base_urls = dict(self._backup_provider_base_urls)
        self.config.backup_model = self.backup_model_picker.current_model()
        self.config_changed.emit()

    # -------------------------------------------------------------- 联动

    def _sync_compatible_controls(self) -> None:
        """json_schema / reasoning_effort 只对兼容接口有意义，其余情况直接藏起来。"""
        provider = self.provider_combo.currentText()
        is_compatible = provider in OPENAI_COMPATIBLE_PROVIDERS
        is_codex = provider == PROVIDER_CODEX_LOCAL
        is_local = provider in LOCAL_CLI_PROVIDERS
        self.base_url_card.setVisible(not is_local)
        self.request_endpoint_card.setVisible(provider == PROVIDER_OPENAI_COMPATIBLE)
        self.api_key_card.setVisible(not is_local)
        backup_is_codex = (
            self.backup_provider_combo.currentText() == PROVIDER_CODEX_LOCAL
        )
        active_codex_backup = self.backup_enabled_chk.isChecked() and backup_is_codex
        self.codex_cli_card.setVisible(
            is_codex or (self.backup_enabled_chk.isChecked() and backup_is_codex)
        )
        self.opencode_cli_card.setVisible(
            provider == PROVIDER_OPENCODE_LOCAL or (
                self.backup_enabled_chk.isChecked()
                and self.backup_provider_combo.currentText() == PROVIDER_OPENCODE_LOCAL
            )
        )
        self.temperature_card.setVisible(
            not is_local
            or (
                self.backup_enabled_chk.isChecked()
                and self.backup_provider_combo.currentText() not in LOCAL_CLI_PROVIDERS
            )
        )
        self.schema_card.setVisible(is_compatible)
        self.reasoning_card.setVisible(is_compatible or is_codex or active_codex_backup)
        self.reasoning_effort_combo.setEnabled(
            (is_compatible or is_codex or active_codex_backup)
            and self.try_reasoning_chk.isChecked()
        )
        if is_codex or active_codex_backup:
            self.reasoning_card.contentLabel.setText(
                "官方目录模型默认 low；自定义模型跟随本机配置。启用后覆盖思考强度。"
            )
        else:
            self.reasoning_card.contentLabel.setText(
                "仅部分模型支持；高强度可能增加耗时或用量。"
            )
        self.model_picker.fetch_button.setText(
            "从 OpenCode 获取" if provider == PROVIDER_OPENCODE_LOCAL else
            "从 Codex 获取" if is_codex else "从服务器拉取"
        )
        self.backup_model_picker.fetch_button.setText(
            "从 OpenCode 获取" if self.backup_provider_combo.currentText() == PROVIDER_OPENCODE_LOCAL else
            "从 Codex 获取" if backup_is_codex else "从服务器拉取"
        )
        self._main_group.adjustSize()
        self._main_group.updateGeometry()

    def _on_catalog_fetched(self, side: str, catalog: object) -> None:
        if self._loading:
            return
        self._codex_catalogs[side] = dict(catalog) if isinstance(catalog, dict) else {}
        self._sync_codex_efforts()

    def _on_primary_model_changed(self, *_args) -> None:
        if self._loading:
            return
        self._sync_codex_efforts()

    def _sync_codex_efforts(self) -> None:
        """Use account-advertised effort choices for the active Codex model(s)."""
        selections: list[tuple[str, str]] = []
        if self.provider_combo.currentText() == PROVIDER_CODEX_LOCAL:
            selections.append(("main", self.model_picker.current_model()))
        if (
            self.backup_enabled_chk.isChecked()
            and self.backup_provider_combo.currentText() == PROVIDER_CODEX_LOCAL
        ):
            selections.append(("backup", self.backup_model_picker.current_model()))
        model_infos = [
            self._codex_catalogs.get(side, {}).get(model_name)
            for side, model_name in selections
        ]
        effort_lists = [
            list(getattr(info, "supported_efforts", ()))
            for info in model_infos
            if info is not None and getattr(info, "supported_efforts", ())
        ]
        if effort_lists:
            choices = effort_lists[0]
            for values in effort_lists[1:]:
                common = [value for value in choices if value in values]
                if common:
                    choices = common
        else:
            choices = list(
                _CODEX_REASONING_FALLBACK if selections else _GENERIC_REASONING_CHOICES
            )
        codex_active = bool(selections)
        if codex_active and not self.try_reasoning_chk.isChecked():
            current = "low" if "low" in choices else ""
        elif not codex_active:
            current = self._provider_reasoning.get(
                self.provider_combo.currentText(),
                (self.try_reasoning_chk.isChecked(), self.config.reasoning_effort),
            )[1]
        else:
            current = self.reasoning_effort_combo.currentText()
        if current not in choices:
            preferred = next((value for value in ("low",) if value in choices), None)
            if preferred is None:
                active_info = next((info for info in model_infos if info is not None), None)
                default = getattr(active_info, "default_effort", "")
                preferred = default if default in choices else choices[0]
            current = preferred
        self.reasoning_effort_combo.blockSignals(True)
        self.reasoning_effort_combo.clear()
        self.reasoning_effort_combo.addItems(choices)
        self.reasoning_effort_combo.setCurrentText(current)
        self.reasoning_effort_combo.blockSignals(False)
        config_effort_changed = self.config.reasoning_effort != current
        self.config.reasoning_effort = current
        self._provider_reasoning[self.provider_combo.currentText()] = (
            self.try_reasoning_chk.isChecked(),
            current,
        )
        if config_effort_changed and not self._loading:
            self._apply()

    def _on_backup_provider_changed(self, provider: str) -> None:
        if self._loading:
            return
        self._backup_provider_explicit = True
        self._switch_backup_provider(provider)
        defaults = PROVIDER_DEFAULTS.get(provider, {})
        if provider == PROVIDER_CODEX_LOCAL:
            self.backup_model_picker.combo.setText("")
        elif defaults.get("model") and not self.backup_model_picker.current_model():
            self.backup_model_picker.combo.setText(defaults["model"])
        self._sync_backup_controls()
        self._sync_codex_efforts()
        self._apply()

    def _switch_backup_provider(self, provider: str) -> None:
        previous = self._current_backup_provider
        if previous == provider:
            return
        if previous and previous != provider:
            self._backup_provider_api_keys[previous] = (
                self.backup_api_key_edit.text().strip()
            )
            self._backup_provider_base_urls[previous] = (
                self.backup_base_url_edit.text().strip()
            )
        self._current_backup_provider = provider
        defaults = PROVIDER_DEFAULTS.get(provider, {})
        self.backup_api_key_edit.setText(
            self._backup_provider_api_keys.get(provider, defaults.get("api_key", ""))
        )
        self.backup_base_url_edit.setText(
            self._backup_provider_base_urls.get(provider, defaults.get("base_url", ""))
        )

    def _sync_backup_controls(self) -> None:
        enabled = self.backup_enabled_chk.isChecked()
        provider = self.backup_provider_combo.currentText()
        is_local = provider in LOCAL_CLI_PROVIDERS
        self.backup_base_url_card.setVisible(not is_local)
        self.backup_request_endpoint_card.setVisible(
            provider == PROVIDER_OPENAI_COMPATIBLE
        )
        self.backup_api_key_card.setVisible(not is_local)
        self.backup_base_url_edit.setEnabled(enabled and not is_local)
        self.backup_request_endpoint_combo.setEnabled(enabled)
        self.backup_api_key_edit.setEnabled(enabled and not is_local)
        self.backup_model_picker.set_enabled(enabled)
        self._sync_compatible_controls()
        self._sync_codex_efforts()

    def _on_provider_changed(self, provider: str) -> None:
        """保存离开的服务商凭据，只显示目标服务商自己的密钥。"""
        previous = self._current_provider
        if previous and previous != provider:
            self._provider_api_keys[previous] = self.api_key_edit.text()
            self._provider_reasoning[previous] = (
                self.try_reasoning_chk.isChecked(),
                self.reasoning_effort_combo.currentText(),
            )
        self._current_provider = provider
        self._loading = True

        defaults = PROVIDER_DEFAULTS.get(provider, {})
        if defaults.get("base_url"):
            self.base_url_edit.setText(defaults["base_url"])

        self.api_key_edit.setText(
            self._provider_api_keys.get(provider, defaults.get("api_key", ""))
        )

        if defaults.get("model") or provider == PROVIDER_CODEX_LOCAL:
            # 默认模型不再是内置下拉项；仍要显示为可编辑的当前值。
            self.model_picker.combo.setText(defaults["model"])
        provider_reasoning = self._provider_reasoning.get(provider)
        if provider_reasoning:
            self.try_reasoning_chk.setChecked(provider_reasoning[0])
            self.reasoning_effort_combo.setCurrentText(provider_reasoning[1])
        elif provider == PROVIDER_CODEX_LOCAL:
            self.try_reasoning_chk.setChecked(False)
            self.reasoning_effort_combo.setCurrentText("low")
        if not self._backup_provider_explicit:
            inherited = (
                PROVIDER_OPENAI_COMPATIBLE
                if provider in LOCAL_CLI_PROVIDERS
                else provider
            )
            self.backup_provider_combo.setCurrentText(inherited)
            self._switch_backup_provider(inherited)
        self._loading = False
        self._sync_compatible_controls()
        self._sync_backup_controls()
        self._apply()

    def _on_reasoning_toggled(self, *_args) -> None:
        self._sync_compatible_controls()
        if self._loading:
            return
        self._sync_codex_efforts()
        self._provider_reasoning[self.provider_combo.currentText()] = (
            self.try_reasoning_chk.isChecked(),
            self.reasoning_effort_combo.currentText(),
        )
        self._apply()

    def _on_backup_toggled(self, *_args) -> None:
        self._sync_backup_controls()
        self._apply()

    def refresh_theme_colors(self) -> None:
        """主题切换后重算状态文字颜色，文本保持不变。"""
        self.model_picker.refresh_status_color()
        self.backup_model_picker.refresh_status_color()
