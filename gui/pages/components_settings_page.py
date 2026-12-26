"""Settings UI for discovering and installing optional local components."""

from __future__ import annotations

import inspect
import html
import json
import math
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from datetime import datetime
from enum import Enum

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, Qt, QUrl, pyqtSignal as Signal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QCompleter,
    QDialog,
    QLabel,
    QHBoxLayout,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    EditableComboBox,
    FluentIcon,
    InfoBar,
    PushButton,
    SettingCard,
    SettingCardGroup,
    SwitchButton,
)

from gui.component_update_presenter import (
    ComponentUpdateAction,
    ComponentUpdatePresenter,
)
from gui.components.component_update_card import ComponentUpdateCard
from gui.components.opencode_cli_card import OpenCodeCLICard
from gui.components.component_update_details_dialog import ComponentUpdateDetailsDialog
from gui.fluent_dialogs import (
    EXTRA_RESULT_BASE,
    ConfirmDialog,
    FileDialog,
    exec_modal,
)
from gui.platform_actions import open_component_folder
from gui.setting_cards import setting_card, wrap_setting_card_text
from gui.line_icons import LineIcon
from gui.native_title_bar import install_native_title_bar_sync
from subforge_app.components import (
    BUNDLED_FALLBACK_MANIFEST_PATH,
    COMPONENT_CATALOG,
    ComponentResolver,
    ComponentService,
    ComponentVersionChoice,
    HealthState,
    OperationPhase,
    OperationSnapshot,
    ResolvedComponent,
    ResolutionSource,
    UpdateDisposition,
    configured_component_resolver,
)
from subforge_app.components.hunspell_catalog import (
    INSTALLABLE_HUNSPELL_ENTRIES,
)
from subforge_app.components.transfer import CancellationToken
from subforge_app.components.whisper_models import SUPPORTED_WHISPER_MODELS
from subforge_app.components.speech_models import (
    SPEECH_MODEL_CATALOG_ERROR,
    SPEECH_MODEL_ENTRIES,
    SpeechModelCatalogEntry,
    speech_model_entry_for_component,
)


_GROUPS = {
    "tools": ("外部工具", ("yt-dlp", "ffmpeg", "deno", "pot-provider")),
    "whisper": (
        "Whisper 资源",
        (
            "whisper-cpu",
            "whisper-cuda",
            "whisper-vad:silero",
        ),
    ),
}

_COMPONENT_ICONS = {
    "yt-dlp": LineIcon.DOWNLOAD,
    "ffmpeg": LineIcon.FILM,
    "deno": LineIcon.CODE,
    "pot-provider": LineIcon.LINK,
    "whisper-cpu": LineIcon.MICROPHONE,
    "whisper-cuda": LineIcon.CHIP,
    "whisper-vad:silero": LineIcon.WAVE,
}

#: 页面自上而下分成三块，也是延迟补建时的步骤粒度。
#:
#: 整页一次建完约 0.35 秒（九个组件行加两个几十项的可搜索下拉），压在一轮事件
#: 循环里就是一次肉眼可见的卡顿；拆成三块后每块都在 0.1 秒上下。顺序即版面顺序，
#: 不能重排。上层怎么用见 `gui/pages/settings_page.py` 的 `BUILD_STEPS`。
BUILD_CHUNKS = ("tools", "whisper", "hunspell")

_DEFAULT_COMPONENT_UPDATE_SETTINGS = {
    "auto_check_enabled": True,
    "interval_hours": 24,
    "last_attempt_at": 0.0,
    "last_success_at": 0.0,
}
_AUTO_CHECK_RETRY_SECONDS = 30 * 60


def _component_icon(component_id: str):
    """Return a GUI-only icon without leaking presentation into the catalog."""

    if component_id.startswith("whisper-model:"):
        return LineIcon.WAVE
    if component_id.startswith("speech-model:"):
        return LineIcon.WAVE
    if component_id.startswith("speech-runtime:"):
        return LineIcon.DOWNLOAD
    if component_id.startswith("hunspell:"):
        return LineIcon.BOOK
    return _COMPONENT_ICONS.get(component_id, LineIcon.PACKAGE)


def _normalize_component_update_settings(section: object) -> dict:
    """Keep page-local settings safe while UserSettingsStore remains authoritative."""

    source = section if isinstance(section, Mapping) else {}
    enabled = source.get("auto_check_enabled")
    interval = source.get("interval_hours")
    try:
        interval_value = float(interval)
    except (TypeError, ValueError):
        interval_value = float("nan")
    if isinstance(interval, bool) or not math.isfinite(interval_value):
        normalized_interval = _DEFAULT_COMPONENT_UPDATE_SETTINGS["interval_hours"]
    else:
        normalized_interval = int(interval_value)

    def timestamp(key: str) -> float:
        value = source.get(key)
        if isinstance(value, bool):
            return 0.0
        try:
            normalized = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return normalized if math.isfinite(normalized) and normalized >= 0 else 0.0

    return {
        "auto_check_enabled": (
            enabled
            if isinstance(enabled, bool)
            else _DEFAULT_COMPONENT_UPDATE_SETTINGS["auto_check_enabled"]
        ),
        "interval_hours": min(168, max(1, normalized_interval)),
        "last_attempt_at": timestamp("last_attempt_at"),
        "last_success_at": timestamp("last_success_at"),
    }


def _format_local_timestamp(value: float) -> str:
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "时间不可用"


def _bundled_fallback_component_ids() -> frozenset[str]:
    """Read only component IDs from the local shipped manifest, failing closed."""
    try:
        data = json.loads(BUNDLED_FALLBACK_MANIFEST_PATH.read_text(encoding="utf-8"))
        components = data["components"]
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError):
        return frozenset()
    if data.get("schema") != 1 or not isinstance(components, list):
        return frozenset()
    ids = []
    for entry in components:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            return frozenset()
        ids.append(entry["id"])
    return frozenset(ids) if len(ids) == len(set(ids)) else frozenset()


class _TaskSignals(QObject):
    succeeded = Signal(object)
    failed = Signal(object)
    completed = Signal(object)


class _ComponentTaskRunner(QObject):
    """Start independent component operations without a concurrency limit."""

    def start(self, task) -> None:
        threading.Thread(
            target=task.run,
            name=f"component-{task.action}-{task.component_id}",
            daemon=True,
        ).start()


class _SnapshotDeliveryMode(Enum):
    NONE = "none"
    CALLBACK_AUTHORITATIVE = "callback_authoritative"
    RETURN_VALUE_FALLBACK = "return_value_fallback"


class ComponentCheckOrigin(str, Enum):
    """Controller-only context that determines notifications and fallback consent."""

    MANUAL_SINGLE = "manual_single"
    MANUAL_ALL = "manual_all"
    STARTUP_AUTO = "startup_auto"


class _FunctionTask(QRunnable):
    def __init__(
        self,
        component_id: str,
        action: str,
        operation: Callable[[], object],
        *,
        owner_service: object | None = None,
        owner_operation_id: str | None = None,
        cleanup_key: tuple[int, str] | None = None,
        snapshot_delivery_mode: _SnapshotDeliveryMode = _SnapshotDeliveryMode.NONE,
    ) -> None:
        super().__init__()
        self.component_id = component_id
        self.action = action
        self._operation = operation
        self.owner_service = owner_service
        self.owner_operation_id = owner_operation_id
        self.cleanup_key = cleanup_key
        self.snapshot_delivery_mode = snapshot_delivery_mode
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            result = self._operation()
        except Exception as error:
            message = str(error).strip() or error.__class__.__name__
            self.signals.failed.emit(
                (
                    self.component_id,
                    self.action,
                    message,
                    self.owner_service,
                    self.owner_operation_id,
                )
            )
        else:
            self.signals.succeeded.emit(
                (
                    self.component_id,
                    self.action,
                    result,
                    self.owner_service,
                    self.owner_operation_id,
                    self.snapshot_delivery_mode,
                )
            )
        finally:
            self.signals.completed.emit(self)


class _FallbackChoiceDialog(ConfirmDialog):
    """Three-way consent dialog; merely opening it never selects fallback.

    继承 `ConfirmDialog`（真正的顶层 `QDialog`）而不是 `MessageBoxBase`：后者是
    `MaskDialogBase`，没有自己的原生窗口，宿主一被禁用就点不动。理由见
    `gui/fluent_dialogs.py` 的模块注释。
    """

    def __init__(self, error: str, parent=None) -> None:
        super().__init__(
            "官方来源检查失败",
            f"{error or '官方来源返回了未知错误'}\n\n"
            "可重试官方来源，或选择使用内置备用清单。",
            parent,
            yes_text="重试官方",
            no_text="取消",
            extra_buttons=("使用备用清单",),
        )
        self.fallback_button = self.extraButtons[0]

    @property
    def choice(self) -> str:
        """从对话框返回码推导选择，不靠按钮槽的执行顺序。

        「兜底清单」是要用户明确同意的操作：任何非「明确点了那个按钮」的结束方式
        （关窗、Esc、还没跑完 exec）都必须落在 cancel 上。
        """
        return {
            QDialog.Accepted: "retry",
            EXTRA_RESULT_BASE: "fallback",
        }.get(self.result(), "cancel")


def _fit_dialog_to_screen(dialog: QDialog) -> None:
    screen = dialog.screen()
    if screen is None:
        dialog.resize(680, 520)
        return
    available = screen.availableGeometry()
    dialog.resize(
        min(680, max(360, available.width() - 32)),
        min(520, max(300, available.height() - 80)),
    )


class _SpeechModelFilesDialog(QDialog):
    """Show direct official links for every allowlisted file of one model."""

    def __init__(self, entry: SpeechModelCatalogEntry, artifacts=None, parent=None):
        super().__init__(parent)
        self.entry = entry
        self.setWindowTitle(f"{entry.repository.rsplit('/', 1)[-1]} 官方文件")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        revision = entry.revision
        rows = artifacts if artifacts is not None else entry.files
        if artifacts:
            revision = getattr(artifacts[0], "url", "").split("/resolve/", 1)[-1].split("/", 1)[0]
        heading = QLabel(
            f"官方仓库：{entry.repository}\n版本：{revision}\n"
            f"许可：{entry.license_name}"
        )
        heading.setWordWrap(True)
        layout.addWidget(heading)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        content = QWidget(scroll)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 6, 0)
        content_layout.setSpacing(8)
        for item in rows:
            filename = item.filename
            url = item.url
            size = item.size
            digest = item.sha256
            label = QLabel(
                f'<a href="{html.escape(url, quote=True)}">'
                f"{html.escape(filename)}</a> · {size:,} bytes"
            )
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setOpenExternalLinks(True)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            label.setToolTip(f"SHA-256: {digest}\n{url}")
            content_layout.addWidget(label)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        close_button = PushButton("关闭", self)
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)
        _fit_dialog_to_screen(self)
        install_native_title_bar_sync(self)


class _SpeechRuntimeFilesDialog(QDialog):
    """Show every pinned official wheel link before a runtime check."""

    def __init__(self, title: str, artifacts, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"{title} 官方下载")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(9)
        heading = QLabel("运行时依赖使用资源锁中固定的官方 Windows wheel。")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        content = QWidget(scroll)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 6, 0)
        content_layout.setSpacing(7)
        for item in artifacts:
            filename = getattr(item, "filename", "")
            url = getattr(item, "url", "")
            if not filename or not url:
                continue
            size = getattr(item, "size", 0)
            digest = getattr(item, "sha256", "")
            license_name = getattr(item, "license", "unknown")
            label = QLabel(
                f'<a href="{html.escape(url, quote=True)}">'
                f"{html.escape(filename)}</a> · {size:,} bytes · "
                f"{html.escape(str(license_name))}"
            )
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setOpenExternalLinks(True)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            label.setToolTip(f"License: {license_name}\nSHA-256: {digest}\n{url}")
            content_layout.addWidget(label)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        close_button = PushButton("关闭", self)
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)
        _fit_dialog_to_screen(self)
        install_native_title_bar_sync(self)


class _CatalogComboBox(EditableComboBox):
    """Searchable combo that never turns free text into a catalog item."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._last_catalog_index = -1

    def setCurrentIndex(self, index: int) -> None:
        super().setCurrentIndex(index)
        if 0 <= index < self.count():
            self._last_catalog_index = index

    def _restore_catalog_item(self) -> None:
        index = self.findText(self.text())
        self.setCurrentIndex(index if index >= 0 else self._last_catalog_index)

    def _onReturnPressed(self) -> None:
        self._restore_catalog_item()

    def focusOutEvent(self, event) -> None:
        self._restore_catalog_item()
        super().focusOutEvent(event)


class ComponentsSettingsPage(QWidget):
    """Own component controls and marshal every slow operation off the GUI thread.

    ``service_factory`` receives a ``callback`` keyword argument. ``resolver`` only
    needs a ``resolve(component_id)`` method, which keeps GUI tests independent from
    the network and real component directories.
    """

    snapshot_received = Signal(object)
    component_installed = Signal(str)
    #: Installation, activation and an explicit global default change all mean
    #: that a cached page-level component path may need to be resolved again.
    component_resolution_changed = Signal(str)
    component_update_settings_changed = Signal(dict)

    def __init__(
        self,
        main_window,
        *,
        service_factory: Callable[..., object] | None = None,
        resolver: object | None = None,
        parent=None,
        defer_build: bool = False,
    ) -> None:
        """建页。

        `defer_build=True` 时只留一个空壳，三块内容与收尾交给调用方逐块补
        （`build_chunk` / `finish_build`），见 :data:`BUILD_CHUNKS`。
        """
        super().__init__(parent)
        self._main_window = main_window
        self._service_factory = service_factory or ComponentService
        self._resolver = resolver or configured_component_resolver()
        self._pool = _ComponentTaskRunner(self)
        # A slow upstream query must not queue local verification behind every
        # network request when the user first opens this page.
        self._resolution_pool = QThreadPool(self)
        self._resolution_pool.setMaxThreadCount(1)
        self._tasks: set[_FunctionTask] = set()
        self._services: dict[str, object] = {}
        self._service_delivery_modes: dict[
            int,
            tuple[weakref.ReferenceType[object], _SnapshotDeliveryMode],
        ] = {}
        self._operation_ids: dict[str, str] = {}
        self._presenters: dict[str, ComponentUpdatePresenter] = {}
        self._rows: dict[str, ComponentUpdateCard] = {}
        self._selected_versions: dict[str, str | None] = {}
        self._version_choices_cache: dict[
            str, tuple[ComponentVersionChoice, ...] | None
        ] = {}
        self._version_history_requests: dict[
            str, tuple[str, CancellationToken]
        ] = {}
        self._prompted_operations: set[str] = set()
        self._fallback_component_ids = _bundled_fallback_component_ids()
        self._fallback_prompt_queue: list[tuple[str, OperationSnapshot, object]] = []
        self._fallback_prompt_active = False
        self._refreshed_operations: set[str] = set()
        self._notified_install_operations: set[str] = set()
        self._notification_events: set[tuple[str, str, str]] = set()
        self._stale_cancel_requests: set[tuple[int, str]] = set()
        self._check_origins: dict[str, ComponentCheckOrigin] = {}
        self._check_all_active = False
        self._check_all_origin: ComponentCheckOrigin | None = None
        self._check_all_generation = 0
        self._check_all_pending: set[str] = set()
        self._check_all_operation_ids: dict[str, str] = {}
        self._check_all_results: dict[str, str] = {}
        self._completed_check_origin: ComponentCheckOrigin | None = None
        self._component_update_settings = dict(_DEFAULT_COMPONENT_UPDATE_SETTINGS)
        self._component_update_settings_applied = False
        self._component_update_result_summary = ""
        self._wall_clock: Callable[[], float] = time.time
        self._alive = True
        self.opencode_cli_card: OpenCodeCLICard | None = None
        self._built_chunks: set[str] = set()
        self._build_finished = False
        self._defer_initial_resolution = bool(defer_build)
        self._local_inventory_started = False
        self._initial_resolutions: deque[str] = deque()
        self.speech_model_rows: dict[str, ComponentUpdateCard] = {}
        self.speech_runtime_rows: dict[str, ComponentUpdateCard] = {}
        self._build_shell()
        self.snapshot_received.connect(self._apply_snapshot)
        self.destroyed.connect(lambda *_: self.shutdown())
        owner_destroyed = getattr(main_window, "destroyed", None)
        if owner_destroyed is not None:
            owner_destroyed.connect(self.shutdown)
        if defer_build:
            return
        for chunk in BUILD_CHUNKS:
            self.build_chunk(chunk)
        self.finish_build()

    def build_chunk(self, key: str) -> None:
        """建出版面里的一块，见 :data:`BUILD_CHUNKS`；已经建过的直接返回。"""
        if key in self._built_chunks:
            return
        if key == "hunspell":
            self._build_hunspell_group(self._body_layout, FluentIcon.DICTIONARY)
        else:
            self._build_component_group(key)
        self._built_chunks.add(key)

    def finish_build(self) -> None:
        """Keep hidden startup pages from reading every installed model/library."""
        if self._build_finished:
            return
        self._build_finished = True
        self._initial_resolutions.extend(
            component_id for component_id in self._rows
            if component_id not in self._initial_resolutions
        )
        self._advance_initial_resolution()
        self._show_legacy_migration_notice()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._advance_initial_resolution()

    def _advance_initial_resolution(self) -> None:
        # One full local verification at a time. Pause between files/components
        # when the page is hidden; explicit installs/checks keep their own tasks.
        if (not self._alive or not self._build_finished
                or (self._defer_initial_resolution and not self.isVisible())):
            return
        self._local_inventory_started = True
        if any(task.action.startswith("resolve") for task in self._tasks):
            return
        while self._initial_resolutions:
            component_id = self._initial_resolutions.popleft()
            presenter = self._presenters.get(component_id)
            if presenter is not None and presenter.resolved is None:
                self.refresh_resolution(component_id)
                return

    def _show_legacy_migration_notice(self) -> None:
        """一次性告知本次启动收编 ``tools/`` 时移动/删除了哪些文件（B-14）。

        删除本身是既定行为，但删的是用户手工摆放的文件，其中「冗余副本」那一类
        甚至没有被导入托管库——只写进日志等于没告诉用户。提示只在启动收编真的动过
        文件时出现，取走即清空，不会每次进页面都弹。
        """

        try:
            from subforge_app.components.maintenance import take_migration_notice

            lines = take_migration_notice()
        except Exception:  # noqa: BLE001 - 提示失败绝不影响组件页可用
            return
        if not lines:
            return
        shown = list(lines[:6])
        if len(lines) > len(shown):
            shown.append(f"……另有 {len(lines) - len(shown)} 项，详见日志。")
        try:
            InfoBar.info(
                title="旧版组件已迁移",
                content="\n".join(shown),
                parent=self.window(),
                duration=12000,
            )
        except Exception:  # noqa: BLE001 - 同上
            return

    @property
    def rows(self) -> dict[str, ComponentUpdateCard]:
        return dict(self._rows)

    @property
    def active_task_count(self) -> int:
        return len(self._tasks)

    @property
    def selected_hunspell_id(self) -> str:
        selector = getattr(self, "hunspell_selector", None)
        value = selector.currentData() if selector is not None else None
        if isinstance(value, str) and value.startswith("hunspell:"):
            return value
        row = getattr(self, "hunspell_row", None)
        return row.component_id if row is not None else ""

    def select_hunspell(self, dictionary_id: str) -> None:
        component_id = f"hunspell:{dictionary_id}"
        for index in range(self.hunspell_selector.count()):
            if self.hunspell_selector.itemData(index) == component_id:
                self.hunspell_selector.setCurrentIndex(index)
                return
        raise KeyError(dictionary_id)

    @property
    def selected_whisper_model_id(self) -> str:
        selector = getattr(self, "whisper_model_selector", None)
        value = selector.currentData() if selector is not None else None
        if isinstance(value, str) and value.startswith("whisper-model:"):
            return value
        row = getattr(self, "whisper_model_row", None)
        return row.component_id if row is not None else ""

    def select_whisper_model(self, model_name: str) -> None:
        component_id = f"whisper-model:{model_name}"
        for index in range(self.whisper_model_selector.count()):
            if self.whisper_model_selector.itemData(index) == component_id:
                self.whisper_model_selector.setCurrentIndex(index)
                return
        raise KeyError(model_name)

    def _build_shell(self) -> None:
        """Build the page controls; component groups remain chunked below them."""
        self._body_layout = QVBoxLayout(self)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(16)

        self.component_updates_overview = SettingCard(
            FluentIcon.UPDATE,
            "组件更新",
            "自动检查：已开启 · 每 24 小时，仅检查，不自动安装",
            self,
        )
        self.auto_check_switch = SwitchButton("已关闭", self)
        self.auto_check_switch.setOnText("已开启")
        self.auto_check_switch.setOffText("已关闭")
        self.auto_check_switch.checkedChanged.connect(self._on_auto_check_toggled)
        self.auto_check_switch.blockSignals(True)
        self.auto_check_switch.setChecked(True)
        self.auto_check_switch.blockSignals(False)
        self.check_all_button = PushButton("检查全部", self)
        self.check_all_button.clicked.connect(self.check_all_components)
        self.component_updates_overview.hBoxLayout.addWidget(
            self.auto_check_switch, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.component_updates_overview.hBoxLayout.addSpacing(12)
        self.component_updates_overview.hBoxLayout.addWidget(
            self.check_all_button, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.component_updates_overview.hBoxLayout.addSpacing(16)
        wrap_setting_card_text(self.component_updates_overview)
        self._body_layout.addWidget(self.component_updates_overview)

        self.global_ffmpeg_button = PushButton("选择 FFmpeg", self)
        self.global_ffmpeg_button.clicked.connect(self._choose_global_ffmpeg)
        self.clear_global_ffmpeg_button = PushButton("恢复默认", self)
        self.clear_global_ffmpeg_button.clicked.connect(self._clear_global_ffmpeg)
        # The shared card builder reserves the same trailing inset as the
        # other settings cards. Wrapping also lets the description yield width
        # to both actions instead of widening the entire scroll page.
        self.ffmpeg_settings_card = setting_card(
            FluentIcon.VIDEO,
            "默认 FFmpeg",
            "供新任务使用；恢复默认使用已安装组件",
            self.global_ffmpeg_button,
            self.clear_global_ffmpeg_button,
        )
        wrap_setting_card_text(self.ffmpeg_settings_card)
        self._body_layout.addWidget(self.ffmpeg_settings_card)
        self._update_component_updates_overview()

    def _choose_global_ffmpeg(self) -> None:
        selected, _filter = FileDialog.getOpenFileName(
            self.window(),
            "选择全局默认 FFmpeg",
            "",
            "FFmpeg (ffmpeg.exe ffmpeg);;所有文件 (*)",
        )
        if selected:
            self._save_global_component_override("ffmpeg", selected)

    def _clear_global_ffmpeg(self) -> None:
        self._save_global_component_override("ffmpeg", None)

    def _save_global_component_override(
        self, component_id: str, path: str | None
    ) -> None:
        """Persist one global default without changing any feature-specific key."""

        try:
            from subforge_app.user_settings import UserSettingsStore

            store = UserSettingsStore()
            current = store.load().get("component_overrides", {})
            overrides = dict(current) if isinstance(current, Mapping) else {}
            if path:
                overrides[component_id] = str(path)
            else:
                overrides.pop(component_id, None)
            store.update_section("component_overrides", overrides)
        except (OSError, RuntimeError, ValueError) as error:
            InfoBar.error(
                title="保存全局组件默认失败",
                content=str(error),
                parent=self.window(),
                duration=6000,
            )
            return
        self._resolver = configured_component_resolver()
        self.refresh_resolution(component_id)
        self.component_resolution_changed.emit(component_id)
        InfoBar.success(
            title="已更新全局组件默认",
            content=("新的任务将使用所选 FFmpeg。" if path else "已恢复使用已安装的 FFmpeg。"),
            parent=self.window(),
            duration=4000,
        )

    def _create_component_card(self, component_id: str) -> ComponentUpdateCard:
        presenter = ComponentUpdatePresenter(component_id)
        card = ComponentUpdateCard(_component_icon(component_id), presenter.view_state)
        card.action_requested.connect(
            lambda action, value=component_id: self._handle_action(value, action)
        )
        self._connect_version_controls(card)
        self._presenters[component_id] = presenter
        self._rows[component_id] = card
        return card

    def _connect_version_controls(self, card: ComponentUpdateCard) -> None:
        card.version_selection_changed.connect(
            lambda version, target=card: self._on_version_selection_changed(
                target, version
            )
        )
        card.version_history_requested.connect(
            lambda target=card: self._request_version_history(target)
        )

    def _request_version_history(self, card: ComponentUpdateCard) -> None:
        component_id = card.component_id
        if (
            not self._alive
            or self._rows.get(component_id) is not card
            or component_id in self._version_history_requests
        ):
            return
        if component_id in self._version_choices_cache:
            card.apply_version_choices(
                self._version_choices_cache[component_id],
                selected_version=self._selected_versions.get(component_id),
            )
            return
        request_id = uuid.uuid4().hex
        service = self._make_service(component_id)
        token = CancellationToken()
        self._version_history_requests[component_id] = (request_id, token)

        def load_versions(value=service, target=component_id):
            method = getattr(value, "available_versions", None)
            if not callable(method):
                return None
            try:
                signature = inspect.signature(method)
            except (TypeError, ValueError):
                return method(target, cancellation_token=token)
            try:
                signature.bind(target, cancellation_token=token)
            except TypeError:
                return method(target)
            return method(target, cancellation_token=token)

        self._submit(
            component_id,
            f"version-history:{request_id}",
            load_versions,
        )

    def _cancel_version_history(self, component_id: str) -> None:
        request = self._version_history_requests.pop(component_id, None)
        if request is not None:
            request[1].cancel()

    def _on_version_selection_changed(
        self, card: ComponentUpdateCard, version: object
    ) -> None:
        component_id = card.component_id
        if self._rows.get(component_id) is not card:
            return
        if self._component_has_active_operation(component_id):
            presenter = self._presenters.get(component_id)
            snapshot = presenter.snapshot if presenter is not None else None
            card.select_version(
                snapshot.requested_version
                if snapshot is not None
                else self._selected_versions.get(component_id)
            )
            return
        if version is not None:
            choices = self._version_choices_cache.get(component_id)
            if choices is None or not any(
                choice.version == version for choice in choices
            ):
                card.select_version(None)
                return
        selected = version if isinstance(version, str) else None
        if self._selected_versions.get(component_id) == selected:
            return
        self._selected_versions[component_id] = selected
        self.check_component(component_id, origin=ComponentCheckOrigin.MANUAL_SINGLE)

    def _build_component_group(self, key: str) -> None:
        group_name, component_ids = _GROUPS[key]
        icon = (
            FluentIcon.MICROPHONE if key == "whisper" else FluentIcon.DEVELOPER_TOOLS
        )
        group = SettingCardGroup(group_name)
        for component_id in component_ids:
            group.addSettingCard(self._create_component_card(component_id))
        if key == "tools":
            self.opencode_cli_card = OpenCodeCLICard(self)
            group.addSettingCard(self.opencode_cli_card)
        if key == "whisper":
            self._build_whisper_model_card(group, icon)
        self._body_layout.addWidget(group)
        if key == "whisper":
            self._build_speech_model_groups()
            self._build_speech_runtime_group()

    def _build_speech_model_groups(self) -> None:
        if SPEECH_MODEL_CATALOG_ERROR is not None:
            group = SettingCardGroup("语音模型")
            message = QLabel(
                "语音模型清单资源损坏或缺失，语音模型管理已停用。\n"
                f"{SPEECH_MODEL_CATALOG_ERROR}"
            )
            message.setWordWrap(True)
            group.addSettingCard(
                setting_card(
                    FluentIcon.MICROPHONE,
                    "语音模型清单不可用",
                    "请修复 resources/speech/models.lock.json 后重启应用。",
                    message,
                )
            )
            self._body_layout.addWidget(group)
            return
        groups = {
            "transcription": SettingCardGroup("Qwen 转写"),
            "alignment": SettingCardGroup("文本对齐"),
        }
        for entry in SPEECH_MODEL_ENTRIES:
            group = groups[entry.purpose]
            card = self._create_component_card(entry.component_id)
            self.speech_model_rows[entry.model_id] = card
            group.addSettingCard(card)
        for key in ("transcription", "alignment"):
            self._body_layout.addWidget(groups[key])

    def _build_speech_runtime_group(self) -> None:
        """Add runtime rows when the runtime lock module is present."""

        try:
            from subforge_app.components.runtime_catalog import (
                RUNTIME_CATALOG_ERROR,
                RUNTIME_PROFILES,
            )
        except ImportError:
            return
        if RUNTIME_CATALOG_ERROR is not None:
            group = SettingCardGroup("语音模型运行时")
            message = QLabel(
                "语音运行时清单资源损坏或缺失，运行时管理已停用。\n"
                f"{RUNTIME_CATALOG_ERROR}"
            )
            message.setWordWrap(True)
            group.addSettingCard(
                setting_card(
                    FluentIcon.DEVELOPER_TOOLS,
                    "运行时清单不可用",
                    "请修复 resources/speech/runtimes.lock.json 后重启应用。",
                    message,
                )
            )
            self._body_layout.addWidget(group)
            return
        profile_ids = (
            "speech-runtime:qwen-transformers-4.57.6",
        )
        profiles = [
            profile
            for profile in RUNTIME_PROFILES.values()
            if getattr(profile, "component_id", "") in profile_ids
        ]
        if not profiles:
            return
        group = SettingCardGroup("语音模型运行时")
        for profile in profiles:
            component_id = getattr(profile, "component_id", "")
            if component_id not in profile_ids:
                continue
            card = self._create_component_card(component_id)
            self.speech_runtime_rows[component_id] = card
            group.addSettingCard(card)
        self._body_layout.addWidget(group)

    def _show_speech_model_files(self, model_id: str) -> None:
        entry = next(
            (item for item in SPEECH_MODEL_ENTRIES if item.model_id == model_id),
            None,
        )
        if entry is None:
            return
        presenter = self._presenters.get(entry.component_id)
        snapshot = presenter.snapshot if presenter is not None else None
        candidate = snapshot.candidate if snapshot is not None else None
        dialog = _SpeechModelFilesDialog(
            entry,
            candidate.artifacts if candidate is not None else None,
            self.window(),
        )
        exec_modal(dialog, "SpeechModelFilesDialog", self.window())

    def _show_runtime_files(self, profile) -> None:
        artifacts = getattr(profile, "files", ())
        if not artifacts:
            return
        title = getattr(profile, "display_name", "语音模型运行时")
        dialog = _SpeechRuntimeFilesDialog(title, artifacts, self.window())
        exec_modal(dialog, "SpeechRuntimeFilesDialog", self.window())

    def _build_whisper_model_card(self, group: SettingCardGroup, icon) -> None:
        if not SUPPORTED_WHISPER_MODELS:
            self.whisper_catalog_error_label = QLabel(
                "Whisper 模型清单不可用，请检查应用资源文件。"
            )
            self.whisper_catalog_error_label.setWordWrap(True)
            group.addSettingCard(
                setting_card(
                    icon,
                    "Whisper 模型",
                    "模型管理已停用",
                    self.whisper_catalog_error_label,
                )
            )
            return

        self.whisper_model_selector = _CatalogComboBox()
        labels = []
        default_index = 0
        for index, entry in enumerate(SUPPORTED_WHISPER_MODELS):
            label = entry.name
            labels.append(label)
            self.whisper_model_selector.addItem(label, userData=entry.component_id)
            if entry.name == "large-v3-turbo":
                default_index = index
        completer = QCompleter(labels, self.whisper_model_selector)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.whisper_model_selector.setCompleter(completer)
        self.whisper_model_selector.setCurrentIndex(default_index)
        self.whisper_model_selector.setMinimumWidth(420)
        group.addSettingCard(
            setting_card(
                icon,
                "Whisper 模型",
                "先选模型，再检查、下载或安装",
                self.whisper_model_selector,
            )
        )

        component_id = str(self.whisper_model_selector.itemData(default_index))
        presenter = ComponentUpdatePresenter(component_id)
        self._presenters[component_id] = presenter
        self.whisper_model_row = ComponentUpdateCard(
            _component_icon(component_id), presenter.view_state
        )
        self._connect_version_controls(self.whisper_model_row)
        self.whisper_model_row.action_requested.connect(
            lambda action: self._handle_action(self.selected_whisper_model_id, action)
        )
        self._rows[component_id] = self.whisper_model_row
        group.addSettingCard(self.whisper_model_row)
        self.whisper_model_selector.currentIndexChanged.connect(
            self._on_whisper_model_selection_changed
        )

    def _on_whisper_model_selection_changed(self, _index: int) -> None:
        component_id = self.selected_whisper_model_id
        previous_id = self.whisper_model_row.component_id
        if component_id == previous_id:
            return
        self._finish_check_all_component(previous_id, "failed")
        self._retire_component(previous_id)
        self._cancel_version_history(previous_id)
        self._selected_versions[previous_id] = None
        self._rows.pop(previous_id, None)
        self._presenters.pop(previous_id, None)
        presenter = ComponentUpdatePresenter(component_id)
        self._presenters[component_id] = presenter
        self.whisper_model_row.apply(presenter.view_state)
        self.whisper_model_row.reset_version_choices()
        self._selected_versions[component_id] = None
        self._rows[component_id] = self.whisper_model_row
        self.refresh_resolution(component_id)

    def _build_hunspell_group(self, layout: QVBoxLayout, icon) -> None:
        group = SettingCardGroup("Hunspell")

        entries = sorted(
            INSTALLABLE_HUNSPELL_ENTRIES,
            key=lambda entry: (
                entry.english_name.casefold(),
                entry.dictionary_id.casefold(),
            ),
        )
        if not entries:
            self.hunspell_catalog_error_label = QLabel(
                "Hunspell 词典清单不可用，请检查应用资源文件。"
            )
            self.hunspell_catalog_error_label.setWordWrap(True)
            group.addSettingCard(
                setting_card(
                    icon,
                    "Hunspell 词典",
                    "词典管理已停用",
                    self.hunspell_catalog_error_label,
                )
            )
            layout.addWidget(group)
            return
        self.hunspell_selector = _CatalogComboBox()
        labels = []
        default_index = 0
        for index, entry in enumerate(entries):
            label = f"{entry.display_name} [{entry.dictionary_id}]"
            labels.append(label)
            self.hunspell_selector.addItem(label, userData=entry.component_id)
            if entry.dictionary_id == "en_US":
                default_index = index
        completer = QCompleter(labels, self.hunspell_selector)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.hunspell_selector.setCompleter(completer)
        self.hunspell_selector.setCurrentIndex(default_index)
        self.hunspell_selector.setMinimumWidth(420)
        group.addSettingCard(
            setting_card(
                icon,
                "Hunspell 词典",
                "先选语言，再检查、下载或安装",
                self.hunspell_selector,
            )
        )

        component_id = str(self.hunspell_selector.itemData(default_index))
        presenter = ComponentUpdatePresenter(component_id)
        self._presenters[component_id] = presenter
        self.hunspell_row = ComponentUpdateCard(
            _component_icon(component_id), presenter.view_state
        )
        self._connect_version_controls(self.hunspell_row)
        self.hunspell_row.action_requested.connect(
            lambda action: self._handle_action(self.selected_hunspell_id, action)
        )
        self._rows[component_id] = self.hunspell_row
        group.addSettingCard(self.hunspell_row)
        self.hunspell_selector.currentIndexChanged.connect(
            self._on_hunspell_selection_changed
        )
        layout.addWidget(group)

    def _on_hunspell_selection_changed(self, _index: int) -> None:
        component_id = self.selected_hunspell_id
        previous_id = self.hunspell_row.component_id
        if component_id == previous_id:
            return
        self._finish_check_all_component(previous_id, "failed")
        self._retire_component(previous_id)
        self._cancel_version_history(previous_id)
        self._selected_versions[previous_id] = None
        self._rows.pop(previous_id, None)
        self._presenters.pop(previous_id, None)
        presenter = ComponentUpdatePresenter(component_id)
        self._presenters[component_id] = presenter
        self.hunspell_row.apply(presenter.view_state)
        self.hunspell_row.reset_version_choices()
        self._selected_versions[component_id] = None
        self._rows[component_id] = self.hunspell_row
        self.refresh_resolution(component_id)

    @property
    def component_update_settings(self) -> dict:
        return dict(self._component_update_settings)

    def apply_component_update_settings(self, section: object) -> None:
        """Apply the complete persisted auto-check section without emitting writes."""

        self._component_update_settings = _normalize_component_update_settings(section)
        self._component_update_settings_applied = True
        self.auto_check_switch.blockSignals(True)
        self.auto_check_switch.setChecked(
            self._component_update_settings["auto_check_enabled"]
        )
        self.auto_check_switch.blockSignals(False)
        self._update_component_updates_overview()

    def maybe_schedule_auto_check(self) -> None:
        """Start an overdue official-only check after settings and page build complete."""

        if (
            not self._alive
            or not self._component_update_settings_applied
            or set(BUILD_CHUNKS) - self._built_chunks
            or self._check_all_active
            or not self._component_update_settings["auto_check_enabled"]
        ):
            return
        now = self._wall_clock()
        last_success = self._component_update_settings["last_success_at"]
        last_attempt = self._component_update_settings["last_attempt_at"]
        interval_seconds = self._component_update_settings["interval_hours"] * 3600
        if last_success > 0 and now - last_success < interval_seconds:
            return
        if last_attempt > 0 and now - last_attempt < _AUTO_CHECK_RETRY_SECONDS:
            return
        self._component_update_settings["last_attempt_at"] = now
        self._emit_component_update_settings()
        self._start_check_batch(ComponentCheckOrigin.STARTUP_AUTO)

    def _on_auto_check_toggled(self, checked: bool) -> None:
        if not self._alive:
            return
        self._component_update_settings["auto_check_enabled"] = bool(checked)
        self._update_component_updates_overview()
        self._emit_component_update_settings()

    def _emit_component_update_settings(self) -> None:
        if self._alive:
            self.component_update_settings_changed.emit(self.component_update_settings)

    def _update_component_updates_overview(self) -> None:
        enabled = self._component_update_settings["auto_check_enabled"]
        last_success = self._component_update_settings["last_success_at"]
        if self._check_all_active:
            result = "正在检查已显示的组件"
        elif self._component_update_result_summary:
            result = self._component_update_result_summary
        elif last_success > 0:
            result = f"最近成功：{_format_local_timestamp(last_success)}"
        else:
            result = "最近成功：从未"
        self.component_updates_overview.setContent(
            f"自动检查：{'已开启' if enabled else '已关闭'} · 每 "
            f"{self._component_update_settings['interval_hours']} 小时，仅检查，不自动安装 · {result}"
        )

    def _retire_component(self, component_id: str) -> None:
        if (not self._check_all_active
                and self._check_all_results.get(component_id) == "pending_resolution"):
            # A replaced selector/query no longer belongs to the completed batch.
            # Do not leave its summary waiting for a card that no longer exists.
            self._check_all_results.pop(component_id)
            self._check_all_operation_ids.pop(component_id, None)
            self._publish_deferred_check_summary_if_settled()
        service = self._services.pop(component_id, None)
        operation_id = self._operation_ids.pop(component_id, None)
        self._check_origins.pop(component_id, None)
        if operation_id is not None:
            self._prompted_operations.discard(operation_id)
            self._refreshed_operations.discard(operation_id)
            self._notified_install_operations.discard(operation_id)
        self._fallback_prompt_queue = [
            item
            for item in self._fallback_prompt_queue
            if not (
                item[0] == component_id
                and (operation_id is None or item[1].operation_id == operation_id)
                and (service is None or item[2] is service)
            )
        ]
        if service is None or operation_id is None:
            return
        try:
            snapshot = service.snapshot(operation_id)
        except Exception:
            return
        if snapshot.phase in {
            OperationPhase.COMPLETE,
            OperationPhase.FAILED,
            OperationPhase.CANCELLED,
        }:
            return

        def cancel_replaced(value=service, op=operation_id):
            value.cancel(op)

        self._submit(
            component_id,
            "retire_cancel",
            cancel_replaced,
            owner_service=service,
            owner_operation_id=operation_id,
            returns_service_snapshot=True,
        )

    def _apply_presenter_state(self, component_id: str) -> None:
        presenter = self._presenters.get(component_id)
        card = self._rows.get(component_id)
        if presenter is not None and card is not None:
            card.apply(presenter.render())

    def refresh_resolution(self, component_id: str) -> None:
        if not self._alive:
            return
        if (self._defer_initial_resolution and not self._local_inventory_started
                and not self.isVisible()):
            if component_id not in self._initial_resolutions:
                self._initial_resolutions.append(component_id)
            return
        presenter = self._presenters.get(component_id)
        card = self._rows.get(component_id)
        if (presenter is not None and card is not None
                and presenter.resolved is None and presenter.snapshot is None):
            card.apply(presenter.set_resolution_pending())
        self._submit(
            component_id,
            "resolve",
            lambda value=component_id: self._resolver.resolve(value),
        )

    def _refresh_after_install(
        self, component_id: str, operation_id: str, service: object
    ) -> None:
        self._submit(
            component_id,
            f"resolve_installed:{operation_id}",
            lambda value=component_id: self._resolver.resolve(value),
            owner_service=service,
            owner_operation_id=operation_id,
        )

    def check_component(
        self,
        component_id: str,
        *,
        origin: ComponentCheckOrigin = ComponentCheckOrigin.MANUAL_SINGLE,
    ) -> None:
        if not self._alive:
            return
        card = self._rows.get(component_id)
        presenter = self._presenters.get(component_id)
        if card is None or presenter is None:
            return
        selected_version = (
            self._selected_versions.get(component_id)
            if origin is ComponentCheckOrigin.MANUAL_SINGLE
            else None
        )
        if origin is not ComponentCheckOrigin.MANUAL_SINGLE:
            self._selected_versions[component_id] = None
            card.select_version(None)
        self._retire_component(component_id)
        self._check_origins[component_id] = origin
        self._operation_ids.pop(component_id, None)
        card.apply(presenter.clear_operation())
        service = self._make_service(component_id)
        self._services[component_id] = service
        card.set_version_selection_enabled(False)

        def check(value=service, target=component_id, selected=selected_version):
            kwargs = {
                "fallback_available": (
                    origin is ComponentCheckOrigin.MANUAL_SINGLE
                    and selected is None
                    and target in self._fallback_component_ids
                )
            }
            if selected is not None:
                kwargs["version"] = selected
            return value.check(target, **kwargs)

        self._submit(
            component_id,
            "check",
            check,
            owner_service=service,
            returns_service_snapshot=True,
        )

    def _make_service(self, component_id: str):
        page_ref = weakref.ref(self)
        service_ref: Callable[[], object | None] = lambda: None

        def callback(snapshot: OperationSnapshot) -> None:
            page = page_ref()
            service = service_ref()
            if service is None:
                return
            if page is None or not page._alive:
                if snapshot.phase not in {
                    OperationPhase.CANCELLING,
                    OperationPhase.CANCELLED,
                    OperationPhase.COMPLETE,
                    OperationPhase.FAILED,
                }:
                    try:
                        service.cancel(snapshot.operation_id)
                    except Exception:
                        pass
                return
            try:
                page.snapshot_received.emit((component_id, snapshot, service))
            except RuntimeError:
                return

        factory = self._service_factory
        try:
            parameters = inspect.signature(factory).parameters.values()
        except (TypeError, ValueError):
            parameters = ()
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
        )
        names = {parameter.name for parameter in parameters}
        kwargs = {}
        if accepts_kwargs or "callback" in names:
            kwargs["callback"] = callback
            delivery_mode = _SnapshotDeliveryMode.CALLBACK_AUTHORITATIVE
        else:
            delivery_mode = _SnapshotDeliveryMode.RETURN_VALUE_FALLBACK
        service = factory(**kwargs)
        service_key = id(service)

        def forget_service_mode(reference) -> None:
            page = page_ref()
            if page is None:
                return
            current = page._service_delivery_modes.get(service_key)
            if current is not None and current[0] is reference:
                page._service_delivery_modes.pop(service_key, None)

        service_ref = weakref.ref(service, forget_service_mode)
        self._service_delivery_modes[service_key] = (service_ref, delivery_mode)
        return service

    def _service_delivery_mode(self, service: object) -> _SnapshotDeliveryMode:
        registered = self._service_delivery_modes.get(id(service))
        if registered is not None and registered[0]() is service:
            return registered[1]
        return _SnapshotDeliveryMode.NONE

    def _handle_action(
        self, component_id: str, action: ComponentUpdateAction | str
    ) -> None:
        try:
            requested = (
                action
                if isinstance(action, ComponentUpdateAction)
                else ComponentUpdateAction(action)
            )
        except (TypeError, ValueError):
            return

        card = self._rows.get(component_id)
        presenter = self._presenters.get(component_id)
        if card is None or presenter is None:
            return

        if requested is ComponentUpdateAction.DETAILS:
            self._show_component_details(component_id)
            return
        if requested is ComponentUpdateAction.OPEN_FOLDER:
            self._open_component_folder(component_id)
            return

        operation_actions = {
            ComponentUpdateAction.CHECK,
            ComponentUpdateAction.RETRY,
            ComponentUpdateAction.INSTALL,
            ComponentUpdateAction.UPDATE,
            ComponentUpdateAction.REPAIR,
            ComponentUpdateAction.INSTALL_MANAGED_COPY,
            ComponentUpdateAction.IMPORT_LOCAL,
        }
        if requested in operation_actions and any(
            task.component_id == component_id
            and not task.action.startswith("version-history:")
            for task in self._tasks
        ):
            return

        if requested in {ComponentUpdateAction.CHECK, ComponentUpdateAction.RETRY}:
            if presenter.resolved is None:
                self.refresh_resolution(component_id)
                return
            self.check_component(component_id)
            return

        service = self._services.get(component_id)
        operation_id = self._operation_ids.get(component_id)
        if (
            service is None
            or operation_id is None
            or presenter.current_operation_id != operation_id
        ):
            return

        if requested in {
            ComponentUpdateAction.INSTALL,
            ComponentUpdateAction.UPDATE,
            ComponentUpdateAction.REPAIR,
            ComponentUpdateAction.INSTALL_MANAGED_COPY,
        }:
            snapshot = presenter.snapshot
            if (
                requested is not presenter.view_state.primary_action
                or snapshot is None
                or snapshot.phase is not OperationPhase.READY
                or snapshot.operation_id != operation_id
                or snapshot.requested_version
                != self._selected_versions.get(component_id)
            ):
                return
            card.set_version_selection_enabled(False)
            self._submit(
                component_id,
                "install",
                lambda value=service, op=operation_id: value.install(op),
                owner_service=service,
                owner_operation_id=operation_id,
                returns_service_snapshot=True,
            )
        elif requested is ComponentUpdateAction.CANCEL:
            if not presenter.view_state.cancellable:
                return
            self._submit(
                component_id,
                "cancel",
                lambda value=service, op=operation_id: value.cancel(op),
                owner_service=service,
                owner_operation_id=operation_id,
                returns_service_snapshot=True,
            )
        elif requested is ComponentUpdateAction.IMPORT_LOCAL:
            snapshot = presenter.snapshot
            if (
                not presenter.view_state.import_enabled
                or snapshot is None
                or snapshot.phase is not OperationPhase.READY
                or snapshot.operation_id != operation_id
            ):
                return
            paths, _selected_filter = FileDialog.getOpenFileNames(
                self.window(),
                "选择离线组件制品",
                "",
                "组件制品 (*.*)",
            )
            selected_paths = tuple(str(path) for path in paths if str(path))
            if not selected_paths:
                return
            self._submit(
                component_id,
                "install_local",
                lambda value=service, op=operation_id, chosen=selected_paths: (
                    value.install_from_local_artifacts(op, chosen)
                ),
                owner_service=service,
                owner_operation_id=operation_id,
                returns_service_snapshot=True,
            )


    def _show_component_details(self, component_id: str) -> None:
        presenter = self._presenters.get(component_id)
        if presenter is None:
            return
        dialog = ComponentUpdateDetailsDialog(
            presenter.view_state,
            presenter.resolved,
            presenter.snapshot,
            self.window(),
        )
        self._add_speech_details_actions(dialog, component_id)
        exec_modal(dialog, "ComponentUpdateDetailsDialog", self.window())

    def _add_speech_details_actions(
        self, dialog: ComponentUpdateDetailsDialog, component_id: str
    ) -> None:
        """Keep official links discoverable without widening component rows."""
        entry = speech_model_entry_for_component(component_id)
        actions = QHBoxLayout()
        if entry is not None:
            official = PushButton("打开官方模型页", dialog)
            official.setObjectName(f"speechModelOfficialLink_{entry.model_id}")
            official.setProperty("officialModelUrl", entry.model_page_url)
            official.clicked.connect(
                lambda _checked=False: QDesktopServices.openUrl(QUrl(entry.model_page_url))
            )
            files = PushButton("查看官方文件链接", dialog)
            files.setObjectName(f"speechModelFiles_{entry.model_id}")
            files.setProperty("officialArtifactUrls", tuple(item.url for item in entry.files))
            files.clicked.connect(
                lambda _checked=False: self._show_speech_model_files(entry.model_id)
            )
            actions.addWidget(official)
            actions.addWidget(files)
        elif component_id in self.speech_runtime_rows:
            from subforge_app.components.runtime_catalog import RUNTIME_PROFILES

            profile = next(
                item for item in RUNTIME_PROFILES.values()
                if item.component_id == component_id
            )
            files = PushButton("查看官方运行时下载链接", dialog)
            files.setObjectName("speechRuntimeFiles_" + component_id.replace(":", "_"))
            files.setProperty("officialArtifactUrls", tuple(item.url for item in profile.files))
            files.clicked.connect(lambda _checked=False: self._show_runtime_files(profile))
            actions.addWidget(files)
        else:
            return
        actions.addStretch(1)
        dialog.layout().insertLayout(dialog.layout().count() - 1, actions)

    def _open_component_folder(self, component_id: str) -> None:
        presenter = self._presenters.get(component_id)
        if presenter is None:
            return
        result = open_component_folder(presenter.resolved)
        if result.opened:
            InfoBar.success(
                title="已打开组件目录",
                content=str(result.path),
                parent=self.window(),
                duration=3000,
            )
        else:
            InfoBar.warning(
                title="无法打开组件目录",
                content=result.error or "系统未能打开该目录。",
                parent=self.window(),
                duration=6000,
            )

    def _submit(
        self,
        component_id: str,
        action: str,
        operation: Callable[[], object],
        *,
        owner_service: object | None = None,
        owner_operation_id: str | None = None,
        cleanup_key: tuple[int, str] | None = None,
        returns_service_snapshot: bool = False,
    ) -> None:
        if not self._alive:
            return
        task = _FunctionTask(
            component_id,
            action,
            operation,
            owner_service=owner_service,
            owner_operation_id=owner_operation_id,
            cleanup_key=cleanup_key,
            snapshot_delivery_mode=(
                self._service_delivery_mode(owner_service)
                if returns_service_snapshot and owner_service is not None
                else _SnapshotDeliveryMode.NONE
            ),
        )
        task.signals.succeeded.connect(self._task_succeeded)
        task.signals.failed.connect(self._task_failed)
        task.signals.completed.connect(self._task_completed)
        self._tasks.add(task)
        selector = None
        is_version_history = action.startswith("version-history:")
        if not is_version_history and component_id.startswith("hunspell:"):
            selector = getattr(self, "hunspell_selector", None)
        elif not is_version_history and component_id.startswith("whisper-model:"):
            selector = getattr(self, "whisper_model_selector", None)
        if selector is not None:
            selector.setEnabled(False)
        pool = self._resolution_pool if action.startswith("resolve") else self._pool
        pool.start(task)

    def _task_succeeded(self, payload: object) -> None:
        if not self._alive:
            return
        (
            component_id,
            action,
            result,
            owner_service,
            owner_operation_id,
            snapshot_delivery_mode,
        ) = payload
        if not self._task_owner_is_current(
            component_id, owner_service, owner_operation_id
        ):
            return
        if action.startswith("version-history:"):
            request_id = action.partition(":")[2]
            request = self._version_history_requests.get(component_id)
            if request is None or request[0] != request_id:
                return
            self._version_history_requests.pop(component_id, None)
            if result is None:
                choices = None
            elif isinstance(result, (tuple, list)) and all(
                isinstance(item, ComponentVersionChoice) for item in result
            ):
                choices = tuple(result)
            else:
                choices = None
            self._version_choices_cache[component_id] = choices
            card = self._rows.get(component_id)
            if card is not None and card.component_id == component_id:
                card.apply_version_choices(
                    choices,
                    selected_version=self._selected_versions.get(component_id),
                )
            return
        if action.startswith("resolve") and isinstance(result, ResolvedComponent):
            presenter = self._presenters.get(component_id)
            card = self._rows.get(component_id)
            if presenter is not None and card is not None:
                card.apply(presenter.apply_resolution(result))
                self._finish_deferred_check_assessment(component_id)
            if action.startswith("resolve_installed:"):
                operation_id = action.partition(":")[2]
                if operation_id not in self._notified_install_operations:
                    self._notified_install_operations.add(operation_id)
                    if (
                        result.source is ResolutionSource.MANAGED
                        and result.health is HealthState.AVAILABLE
                    ):
                        self.component_installed.emit(component_id)
                        self.component_resolution_changed.emit(component_id)
                        self._notify_operation_once(
                            component_id,
                            operation_id,
                            "install-complete",
                            "success",
                            "组件安装完成",
                            self._component_display_name(component_id),
                            4000,
                        )
                    elif result.source is ResolutionSource.MANAGED:
                        self._notify_operation_once(
                            component_id,
                            operation_id,
                            "install-unhealthy",
                            "error",
                            "组件安装未生效",
                            (
                                f"{self._component_display_name(component_id)} "
                                "安装后的健康检查未通过，未确认托管副本已生效。"
                            ),
                            6000,
                        )
                    else:
                        self._notify_operation_once(
                            component_id,
                            operation_id,
                            "install-shadowed",
                            "warning",
                            "托管副本尚未生效",
                            (
                                f"{self._component_display_name(component_id)} 已完成安装，"
                                "但当前仍由外部组件优先使用。"
                            ),
                            6000,
                        )
        elif (
            isinstance(result, OperationSnapshot)
            and snapshot_delivery_mode
            is _SnapshotDeliveryMode.RETURN_VALUE_FALLBACK
        ):
            if owner_service is None:
                self._apply_snapshot((component_id, result))
            else:
                self._apply_snapshot((component_id, result, owner_service))

    def _render_operation_error(
        self,
        component_id: str,
        message: str,
        operation_id: str | None,
    ) -> None:
        presenter = self._presenters.get(component_id)
        card = self._rows.get(component_id)
        if presenter is None or card is None:
            return
        current = presenter.snapshot
        effective_id = (
            operation_id
            or (current.operation_id if current is not None else None)
            or self._operation_ids.get(component_id)
            or f"{component_id}:operation-error"
        )
        self._operation_ids.setdefault(component_id, effective_id)
        presenter.expect_operation(effective_id)
        failed = OperationSnapshot(
            effective_id,
            component_id,
            OperationPhase.FAILED,
            candidate=current.candidate if current is not None else None,
            error=message,
            bytes_done=current.bytes_done if current is not None else 0,
            bytes_total=current.bytes_total if current is not None else None,
        )
        if presenter.apply_snapshot(failed, expected_operation_id=effective_id):
            card.apply(presenter.view_state)

    def _component_display_name(self, component_id: str) -> str:
        presenter = self._presenters.get(component_id)
        if presenter is None:
            return component_id
        return presenter.view_state.name

    def _notify_operation_once(
        self,
        component_id: str,
        operation_id: str | None,
        event_kind: str,
        level: str,
        title: str,
        content: str,
        duration: int,
    ) -> bool:
        """Show one operation-scoped InfoBar and reject duplicate snapshots/results."""

        effective_id = operation_id or f"{component_id}:unclaimed"
        key = (component_id, effective_id, event_kind)
        if not self._alive or key in self._notification_events:
            return False
        self._notification_events.add(key)
        notifier = getattr(InfoBar, level)
        notifier(
            title=title,
            content=content,
            parent=self.window(),
            duration=duration,
        )
        return True

    def _operation_belongs_to_check_all(
        self, component_id: str, operation_id: str | None
    ) -> bool:
        expected = self._check_all_operation_ids.get(component_id)
        if expected is not None:
            return operation_id == expected
        return self._check_all_active and component_id in self._check_all_pending

    def _notify_check_result_once(
        self, component_id: str, operation_id: str
    ) -> None:
        if self._operation_belongs_to_check_all(component_id, operation_id):
            return
        presenter = self._presenters.get(component_id)
        if presenter is None:
            return
        state = presenter.view_state
        if state.disposition is UpdateDisposition.UP_TO_DATE:
            self._notify_operation_once(
                component_id,
                operation_id,
                "check-latest",
                "success",
                "组件已是最新",
                state.name,
                3000,
            )
        elif state.disposition is UpdateDisposition.UPDATE_AVAILABLE:
            version = state.available_version or "新版本"
            self._notify_operation_once(
                component_id,
                operation_id,
                "check-update",
                "info",
                "发现组件更新",
                f"{state.name}：{version}",
                5000,
            )

    def _notify_operation_failure_once(
        self,
        component_id: str,
        operation_id: str | None,
        message: str,
    ) -> None:
        if self._operation_belongs_to_check_all(component_id, operation_id):
            return
        self._notify_operation_once(
            component_id,
            operation_id,
            "operation-failed",
            "error",
            "组件操作失败",
            message,
            6000,
        )

    def _task_failed(self, payload: object) -> None:
        if not self._alive:
            return
        component_id, action, message, owner_service, owner_operation_id = payload
        if not self._task_owner_is_current(
            component_id, owner_service, owner_operation_id
        ):
            return
        if action.startswith("version-history:"):
            request_id = action.partition(":")[2]
            request = self._version_history_requests.get(component_id)
            if request is not None and request[0] == request_id:
                self._version_history_requests.pop(component_id, None)
                card = self._rows.get(component_id)
                if card is not None and card.component_id == component_id:
                    card.set_version_history_failed()
            return
        failure_operation_id = (
            owner_operation_id
            or self._operation_ids.get(component_id)
            or (
                f"{component_id}:request:{id(owner_service)}"
                if owner_service is not None
                else f"{component_id}:{action}"
            )
        )
        check_all_operation = self._operation_belongs_to_check_all(
            component_id, failure_operation_id
        )
        if action in {"cancel", "stale_cancel"}:
            # 取消被拒绝不是安装失败：服务拒绝的是这次取消请求，原来的安装仍在
            # 继续跑。把它渲染成「组件操作失败/重试」会覆盖掉真实的操作状态，
            # 让用户以为装崩了（N-20）。
            if action == "cancel":
                self._finish_check_all_component(component_id, "failed")
            self._report_cancel_rejected(
                component_id,
                action,
                message,
                owner_service,
                owner_operation_id,
                notify_user=not check_all_operation,
            )
            return
        presenter = self._presenters.get(component_id)
        card = self._rows.get(component_id)
        if presenter is not None and card is not None:
            if action.startswith("resolve"):
                self._finish_deferred_check_assessment(component_id, failed=True)
                card.apply(presenter.set_resolution_error(message))
            else:
                self._render_operation_error(
                    component_id,
                    message,
                    failure_operation_id,
                )
        if action in {"check", "retry_official", "approve_fallback"}:
            self._finish_check_all_component(component_id, "failed")
        if not action.startswith("resolve") and not check_all_operation:
            self._notify_operation_failure_once(
                component_id,
                failure_operation_id,
                message,
            )

    def _report_cancel_rejected(
        self,
        component_id: str,
        action: str,
        message: str,
        owner_service: object | None,
        owner_operation_id: str | None,
        *,
        notify_user: bool,
    ) -> None:
        """Keep the running operation's own state after a refused cancel."""

        service = owner_service or self._services.get(component_id)
        operation_id = owner_operation_id or self._operation_ids.get(component_id)
        presenter = self._presenters.get(component_id)
        card = self._rows.get(component_id)
        if presenter is not None and card is not None and service is not None and operation_id is not None:
            try:
                snapshot = service.snapshot(operation_id)
            except Exception:
                snapshot = None
            if snapshot is not None and snapshot.operation_id == operation_id:
                if presenter.apply_snapshot(
                    snapshot, expected_operation_id=operation_id
                ):
                    card.apply(presenter.view_state)
        if action != "cancel" or not notify_user:
            # 陈旧服务的自动取消和批量检查的内部收尾都不单独打扰用户。
            return
        self._notify_operation_once(
            component_id,
            operation_id,
            "cancel-rejected",
            "warning",
            "无法取消",
            message,
            6000,
        )

    def _task_completed(self, task: object) -> None:
        self._tasks.discard(task)
        if task.cleanup_key is not None:
            self._stale_cancel_requests.discard(task.cleanup_key)
        card = self._rows.get(task.component_id)
        if card is not None:
            card.set_version_selection_enabled(
                not self._component_has_active_operation(task.component_id)
            )
        if hasattr(self, "hunspell_selector") and not any(
            item.component_id.startswith("hunspell:") for item in self._tasks
        ):
            self.hunspell_selector.setEnabled(True)
        if hasattr(self, "whisper_model_selector") and not any(
            item.component_id.startswith("whisper-model:") for item in self._tasks
        ):
            self.whisper_model_selector.setEnabled(True)
        self._advance_initial_resolution()

    def _task_owner_is_current(
        self,
        component_id: str,
        owner_service: object | None,
        owner_operation_id: str | None,
    ) -> bool:
        if (
            owner_service is not None
            and self._services.get(component_id) is not owner_service
        ):
            return False
        return owner_operation_id is None or self._operation_ids.get(
            component_id
        ) == owner_operation_id

    def _apply_snapshot(self, payload: object) -> None:
        if not self._alive:
            return
        if len(payload) == 3:
            component_id, snapshot, service = payload
            if self._services.get(component_id) is not service:
                self._cancel_stale_operation(component_id, snapshot, service)
                return
        else:
            component_id, snapshot = payload
        card = self._rows.get(component_id)
        presenter = self._presenters.get(component_id)
        if card is None or presenter is None:
            return
        operation_id = self._operation_ids.get(component_id)
        if operation_id is not None and operation_id != snapshot.operation_id:
            return
        if operation_id is None:
            operation_id = snapshot.operation_id
            self._operation_ids[component_id] = operation_id
            presenter.expect_operation(operation_id)
            if component_id in self._check_all_pending:
                self._check_all_operation_ids[component_id] = operation_id
        if not presenter.apply_snapshot(
            snapshot, expected_operation_id=operation_id
        ):
            return
        card.apply(presenter.view_state)
        card.set_version_selection_enabled(
            not self._component_has_active_operation(component_id)
        )
        if snapshot.phase is OperationPhase.READY:
            self._notify_check_result_once(component_id, snapshot.operation_id)
            self._finish_check_all_ready(component_id, snapshot.operation_id)
        elif snapshot.phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT:
            origin = self._check_origins.get(
                component_id, ComponentCheckOrigin.MANUAL_SINGLE
            )
            if origin is ComponentCheckOrigin.MANUAL_SINGLE and snapshot.operation_id not in self._prompted_operations:
                self._prompted_operations.add(snapshot.operation_id)
                if component_id in self._fallback_component_ids:
                    self._handle_fallback_consent(component_id, snapshot)
                else:
                    service = self._services.get(component_id)
                    if service is not None:
                        self._submit(
                            component_id,
                            "cancel",
                            lambda value=service, op=snapshot.operation_id: value.cancel(
                                op
                            ),
                            owner_service=service,
                            owner_operation_id=snapshot.operation_id,
                            returns_service_snapshot=True,
                        )
            elif origin is not ComponentCheckOrigin.MANUAL_SINGLE:
                # Batch and startup checks are official-only.  Service normally
                # returns FAILED for them; fail closed if an unexpected service
                # implementation ever asks for consent instead.
                service = self._services.get(component_id)
                if service is not None:
                    self._submit(
                        component_id,
                        "cancel",
                        lambda value=service, op=snapshot.operation_id: value.cancel(op),
                        owner_service=service,
                        owner_operation_id=snapshot.operation_id,
                        returns_service_snapshot=True,
                    )
        elif snapshot.phase is OperationPhase.COMPLETE:
            if snapshot.operation_id not in self._refreshed_operations:
                self._refreshed_operations.add(snapshot.operation_id)
                service = self._services.get(component_id)
                if service is not None:
                    self._refresh_after_install(
                        component_id, snapshot.operation_id, service
                    )
        elif snapshot.phase in {
            OperationPhase.FAILED,
            OperationPhase.CANCELLED,
        }:
            if snapshot.phase is OperationPhase.FAILED:
                self._notify_operation_failure_once(
                    component_id,
                    snapshot.operation_id,
                    snapshot.error or "组件检查或安装失败。",
                )
            self._finish_check_all_component(component_id, "failed")

    def _cancel_stale_operation(
        self, component_id: str, snapshot: OperationSnapshot, service: object
    ) -> None:
        if snapshot.phase in {
            OperationPhase.COMPLETE,
            OperationPhase.FAILED,
            OperationPhase.CANCELLED,
        }:
            return
        key = (id(service), snapshot.operation_id)
        if key in self._stale_cancel_requests:
            return
        self._stale_cancel_requests.add(key)

        def cancel_stale(value=service, op=snapshot.operation_id):
            value.cancel(op)

        self._submit(
            component_id,
            "stale_cancel",
            cancel_stale,
            owner_service=service,
            owner_operation_id=snapshot.operation_id,
            cleanup_key=key,
            returns_service_snapshot=True,
        )

    def _handle_fallback_consent(
        self, component_id: str, snapshot: OperationSnapshot
    ) -> None:
        if not self._alive:
            return
        service = self._services.get(component_id)
        if service is None:
            return
        self._fallback_prompt_queue.append((component_id, snapshot, service))
        if self._fallback_prompt_active:
            return
        self._fallback_prompt_active = True
        try:
            while self._alive and self._fallback_prompt_queue:
                queued_id, queued_snapshot, queued_service = (
                    self._fallback_prompt_queue.pop(0)
                )
                if not self._fallback_request_is_current(
                    queued_id, queued_snapshot.operation_id, queued_service
                ):
                    continue
                choice = self._ask_fallback_action(queued_snapshot)
                if not self._alive:
                    break
                if not self._fallback_request_is_current(
                    queued_id, queued_snapshot.operation_id, queued_service
                ):
                    continue
                self._apply_fallback_choice(
                    queued_id, queued_snapshot.operation_id, queued_service, choice
                )
        finally:
            self._fallback_prompt_active = False
            if not self._alive:
                self._fallback_prompt_queue.clear()

    def _fallback_request_is_current(
        self, component_id: str, operation_id: str, service: object
    ) -> bool:
        if self._services.get(component_id) is not service:
            return False
        presenter = self._presenters.get(component_id)
        if presenter is None or presenter.current_operation_id != operation_id:
            return False
        try:
            snapshot = service.snapshot(operation_id)
        except Exception:
            return False
        return snapshot.phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT

    def _apply_fallback_choice(
        self, component_id: str, operation_id: str, service: object, choice: str
    ) -> None:
        if choice == "retry":
            self._prompted_operations.discard(operation_id)
            self._submit(
                component_id,
                "retry_official",
                lambda value=service, op=operation_id: value.retry_official(op),
                owner_service=service,
                owner_operation_id=operation_id,
                returns_service_snapshot=True,
            )
        elif choice == "fallback":
            self._submit(
                component_id,
                "approve_fallback",
                lambda value=service, op=operation_id: value.approve_fallback(op),
                owner_service=service,
                owner_operation_id=operation_id,
                returns_service_snapshot=True,
            )
        else:
            self._submit(
                component_id,
                "cancel",
                lambda value=service, op=operation_id: value.cancel(op),
                owner_service=service,
                owner_operation_id=operation_id,
                returns_service_snapshot=True,
            )

    def _ask_fallback_action(self, snapshot: OperationSnapshot) -> str:
        dialog = _FallbackChoiceDialog(
            snapshot.error or "官方来源返回了未知错误",
            self.window(),
        )
        exec_modal(dialog, "FallbackChoiceDialog", self.window())
        return dialog.choice

    def _component_has_active_operation(self, component_id: str) -> bool:
        if any(
            task.component_id == component_id
            and task.action != "resolve"
            and not task.action.startswith("version-history:")
            for task in self._tasks
        ):
            return True
        presenter = self._presenters.get(component_id)
        snapshot = presenter.snapshot if presenter is not None else None
        return snapshot is not None and snapshot.phase not in {
            OperationPhase.READY,
            OperationPhase.COMPLETE,
            OperationPhase.FAILED,
            OperationPhase.CANCELLED,
        }

    def check_all_components(self) -> None:
        """Manually check built cards without installing or requesting fallback."""

        self._start_check_batch(ComponentCheckOrigin.MANUAL_ALL)

    def _start_check_batch(self, origin: ComponentCheckOrigin) -> None:
        """Check built rows while preserving each row's current operation ownership."""

        if not self._alive or self._check_all_active:
            return
        component_ids = tuple(self._rows)
        self._check_all_generation += 1
        self._check_all_active = True
        self._check_all_origin = origin
        self._completed_check_origin = None
        self._check_all_pending = set(component_ids)
        self._check_all_operation_ids.clear()
        self._check_all_results.clear()
        self.check_all_button.setEnabled(False)
        self._update_component_updates_overview()
        if not component_ids:
            self._complete_check_all()
            return
        for component_id in component_ids:
            if self._component_has_active_operation(component_id):
                self._finish_check_all_component(component_id, "skipped_busy")
                continue
            try:
                self.check_component(component_id, origin=origin)
            except Exception as error:  # noqa: BLE001 - isolate one card from the batch
                message = str(error).strip() or error.__class__.__name__
                operation_id = (
                    f"check-all-{self._check_all_generation}:{component_id}"
                )
                self._check_all_operation_ids[component_id] = operation_id
                self._render_operation_error(component_id, message, operation_id)
                self._finish_check_all_component(component_id, "failed")

    def _finish_check_all_ready(
        self, component_id: str, operation_id: str
    ) -> None:
        if not self._check_all_active or component_id not in self._check_all_pending:
            return
        expected = self._check_all_operation_ids.get(component_id)
        if expected is not None and expected != operation_id:
            return
        presenter = self._presenters.get(component_id)
        disposition = (
            presenter.view_state.disposition
            if presenter is not None
            else UpdateDisposition.UNKNOWN
        )
        if presenter is not None and presenter.resolved is None:
            category = "failed" if presenter.view_state.error_details else "pending_resolution"
        elif disposition is UpdateDisposition.UPDATE_AVAILABLE:
            category = "updates"
        elif disposition is UpdateDisposition.UP_TO_DATE:
            category = "latest"
        else:
            category = "pending_install"
        self._finish_check_all_component(component_id, category)

    def _finish_deferred_check_assessment(self, component_id: str, *, failed: bool = False) -> None:
        """Compare an upstream result only after the local bytes are verified."""
        if self._check_all_results.get(component_id) != "pending_resolution":
            return
        presenter = self._presenters.get(component_id)
        snapshot = presenter.snapshot if presenter is not None else None
        if (snapshot is None or snapshot.phase is not OperationPhase.READY
                or self._check_all_operation_ids.get(component_id) != snapshot.operation_id):
            return
        disposition = presenter.view_state.disposition
        self._check_all_results[component_id] = "failed" if failed else {
            UpdateDisposition.UPDATE_AVAILABLE: "updates",
            UpdateDisposition.UP_TO_DATE: "latest",
        }.get(disposition, "pending_install")
        self._publish_deferred_check_summary_if_settled()

    def _publish_deferred_check_summary_if_settled(self) -> None:
        if (not self._check_all_active and self._completed_check_origin is not None
                and "pending_resolution" not in self._check_all_results.values()):
            self._publish_check_all_summary(self._completed_check_origin, record_success=False)

    def _finish_check_all_component(self, component_id: str, category: str) -> None:
        if not self._check_all_active or component_id not in self._check_all_pending:
            return
        self._check_all_results[component_id] = category
        self._check_all_pending.discard(component_id)
        if not self._check_all_pending:
            self._complete_check_all()

    def _complete_check_all(self) -> None:
        if not self._check_all_active:
            return
        origin = self._check_all_origin
        self._check_all_active = False
        self._check_all_origin = None
        self._completed_check_origin = origin
        self.check_all_button.setEnabled(self._alive)
        self._publish_check_all_summary(origin, record_success=True)

    def _publish_check_all_summary(
        self, origin: ComponentCheckOrigin | None, *, record_success: bool,
    ) -> None:
        counts = {
            key: sum(1 for value in self._check_all_results.values() if value == key)
            for key in (
                "updates",
                "latest",
                "pending_install",
                "pending_resolution",
                "failed",
                "skipped_busy",
            )
        }
        if origin is ComponentCheckOrigin.STARTUP_AUTO:
            successful = bool(self._check_all_results) and not (
                counts["failed"] or counts["skipped_busy"]
            )
            if successful and record_success:
                self._component_update_settings["last_success_at"] = self._wall_clock()
                self._emit_component_update_settings()
            self._component_update_result_summary = (
                f"刚刚检查：有更新 {counts['updates']}"
                if counts["updates"]
                else "最近自动检查完成"
            )
            if counts["pending_resolution"]:
                self._component_update_result_summary += (
                    f" · 本地安装待校验 {counts['pending_resolution']}（进入组件页后校验）"
                )
            self._update_component_updates_overview()
            if self._alive and counts["updates"]:
                self._notify_operation_once(
                    "check-all", f"check-all-{self._check_all_generation}",
                    "updates", "info", "发现组件更新",
                    f"有更新 {counts['updates']} · 其余结果请查看组件列表", 6000,
                )
        elif self._alive:
            self._component_update_result_summary = (
                f"刚刚检查：有更新 {counts['updates']} · 已最新 {counts['latest']}"
            )
            self._update_component_updates_overview()
            if not record_success:
                return
            InfoBar.info(
                title="检查全部完成",
                content=(
                    f"有更新 {counts['updates']} · 已最新 {counts['latest']} · "
                    f"缺失或待安装 {counts['pending_install']} · "
                    f"本地安装待校验 {counts['pending_resolution']} · "
                    f"失败或取消 {counts['failed']} · 忙碌跳过 {counts['skipped_busy']}"
                ),
                parent=self.window(),
                duration=6000,
            )

    def shutdown(self) -> None:
        if self.opencode_cli_card is not None:
            self.opencode_cli_card.shutdown()
        if not self._alive:
            return
        self._alive = False
        self._initial_resolutions.clear()
        self._fallback_prompt_queue.clear()
        self._check_all_active = False
        self._check_all_origin = None
        self._check_all_pending.clear()
        self.check_all_button.setEnabled(False)
        for _request_id, token in self._version_history_requests.values():
            token.cancel()
        self._version_history_requests.clear()
        for component_id, service in tuple(self._services.items()):
            operation_id = self._operation_ids.get(component_id)
            if operation_id is None:
                continue
            try:
                snapshot = service.snapshot(operation_id)
                if snapshot.phase not in {
                    OperationPhase.COMPLETE,
                    OperationPhase.FAILED,
                    OperationPhase.CANCELLED,
                }:
                    service.cancel(operation_id)
            except Exception:
                pass

    def closeEvent(self, event) -> None:
        self.shutdown()
        super().closeEvent(event)
