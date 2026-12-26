"""Compact Fluent setting row for one component-update view state."""

from __future__ import annotations

from PyQt5.QtCore import QEvent, QSignalBlocker, QTimer, Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import QSizePolicy
from qfluentwidgets import (
    ComboBox,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    SettingCard,
    ToolButton,
)

from gui.fluent_theme import apply_primary_button_style
from gui.line_icons import LineIcon
from gui.component_update_presenter import (
    ComponentUpdateAction,
    ComponentUpdateViewState,
)
from subforge_app.components import HealthState, OperationPhase


_ACTION_TEXT = {
    ComponentUpdateAction.CHECK: "检查",
    ComponentUpdateAction.INSTALL: "立即安装",
    ComponentUpdateAction.UPDATE: "立即更新",
    ComponentUpdateAction.REPAIR: "修复安装",
    ComponentUpdateAction.INSTALL_MANAGED_COPY: "安装托管副本",
    ComponentUpdateAction.RETRY: "重试",
}


class _VersionComboBox(ComboBox):
    popup_opened = Signal()

    def _showComboMenu(self) -> None:
        self.popup_opened.emit()
        super()._showComboMenu()


class ComponentUpdateCard(SettingCard):
    """Render-only component card with a stable enum action vocabulary.

    The widget never derives behavior from visible copy. :meth:`apply` is the
    only render entry point and always receives the full immutable view state.
    """

    action_requested = Signal(object)
    version_selection_changed = Signal(object)
    version_history_requested = Signal()

    def __init__(self, icon, state: ComponentUpdateViewState, parent=None) -> None:
        if not isinstance(state, ComponentUpdateViewState):
            raise TypeError("state must be a ComponentUpdateViewState")
        super().__init__(icon, state.name, state.summary_text, parent)
        self._state = state
        self._summary_text = state.summary_text
        self._primary_action: ComponentUpdateAction | None = None
        self._version_history_loaded = False
        self._version_history_requested = False
        self._version_menu_generation = 0
        self.setObjectName("componentUpdateCard")
        self.setIconSize(22, 22)
        self._build_ui()
        self.apply(state)

    def _build_ui(self) -> None:
        for index in range(self.hBoxLayout.count()):
            if self.hBoxLayout.itemAt(index).spacerItem() is not None:
                self.hBoxLayout.setStretch(index, 0)
        self.hBoxLayout.setStretchFactor(self.vBoxLayout, 1)
        self.vBoxLayout.setAlignment(
            self.contentLabel, Qt.AlignmentFlag.AlignVCenter
        )
        self.version_selector = _VersionComboBox(self)
        self.version_selector.setObjectName("componentVersionSelector")
        self.version_selector.setFixedWidth(178)
        self.version_selector.setToolTip(
            "选择最新版本或已核验的历史版本；展开时读取历史版本列表"
        )
        self.version_selector.addItem("最新版本", userData=None)
        self.version_selector.currentIndexChanged.connect(
            self._on_version_selection_changed
        )
        self.version_selector.popup_opened.connect(self._request_version_history)
        self.progress_bar = ProgressBar(self)
        self.progress_bar.setObjectName("componentUpdateProgress")
        self.progress_bar.setFixedWidth(120)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.import_button = PushButton("导入", self)
        self.import_button.setIcon(LineIcon.DOWNLOAD)
        self.import_button.setToolTip("导入已检查的离线制品")
        self.import_button.clicked.connect(
            lambda _checked=False: self.action_requested.emit(
                ComponentUpdateAction.IMPORT_LOCAL
            )
        )
        self.folder_button = ToolButton(LineIcon.FOLDER, self)
        self.folder_button.setToolTip("打开组件目录")
        self.folder_button.clicked.connect(
            lambda _checked=False: self.action_requested.emit(
                ComponentUpdateAction.OPEN_FOLDER
            )
        )
        self.details_button = ToolButton(LineIcon.INFO, self)
        self.details_button.setToolTip("查看组件详情")
        self.details_button.clicked.connect(
            lambda _checked=False: self.action_requested.emit(
                ComponentUpdateAction.DETAILS
            )
        )
        self.cancel_button = PushButton("取消", self)
        self.cancel_button.clicked.connect(
            lambda _checked=False: self.action_requested.emit(
                ComponentUpdateAction.CANCEL
            )
        )
        self.primary_button = PrimaryPushButton(self)
        apply_primary_button_style(self.primary_button)
        self.primary_button.clicked.connect(self._request_primary_action)
        self.hBoxLayout.addWidget(
            self.version_selector, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.hBoxLayout.addSpacing(8)
        self.hBoxLayout.addWidget(self.progress_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout.addSpacing(8)
        self.hBoxLayout.addWidget(self.import_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout.addWidget(self.folder_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout.addWidget(self.details_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout.addWidget(self.primary_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout.addSpacing(16)
        self.titleLabel.setTextFormat(Qt.TextFormat.PlainText)
        self.contentLabel.setTextFormat(Qt.TextFormat.PlainText)
        self.contentLabel.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.contentLabel.setMinimumWidth(0)
        self.contentLabel.setToolTipDuration(0)
        self.contentLabel.installEventFilter(self)

    def _request_primary_action(self, _checked: bool = False) -> None:
        action = self._primary_action
        if action is not None:
            self.action_requested.emit(action)

    def apply(self, state: ComponentUpdateViewState) -> None:
        """Replace every visible field from one complete immutable state."""

        if not isinstance(state, ComponentUpdateViewState):
            raise TypeError("state must be a ComponentUpdateViewState")
        self._state = state
        self._primary_action = state.primary_action
        if state.operation_phase in {
            OperationPhase.QUERYING_UPSTREAM,
            OperationPhase.QUERYING_FALLBACK,
            OperationPhase.DOWNLOADING,
            OperationPhase.VERIFYING,
            OperationPhase.INSTALLING,
            OperationPhase.CANCELLING,
        }:
            self.version_selector.setEnabled(False)
        else:
            self.version_selector.setEnabled(True)

        self.titleLabel.setText(state.name)
        self._summary_text = state.summary_text
        self.contentLabel.setToolTip(state.summary_tooltip)

        self._apply_progress(state)
        secondary = frozenset(state.secondary_actions)
        self.details_button.setVisible(ComponentUpdateAction.DETAILS in secondary)
        self.folder_button.setVisible(
            ComponentUpdateAction.OPEN_FOLDER in secondary
        )
        self.import_button.setEnabled(state.import_enabled)
        self.import_button.setToolTip(state.import_tooltip)
        self.cancel_button.setVisible(ComponentUpdateAction.CANCEL in secondary)

        if state.primary_action is None:
            self.primary_button.hide()
            self.primary_button.setEnabled(False)
            self.primary_button.setText("")
        else:
            label = _ACTION_TEXT[state.primary_action]
            if state.selected_version and state.primary_action in {
                ComponentUpdateAction.INSTALL,
                ComponentUpdateAction.UPDATE,
                ComponentUpdateAction.REPAIR,
                ComponentUpdateAction.INSTALL_MANAGED_COPY,
            }:
                label = "安装所选版本"
            self.primary_button.setText(label)
            self.primary_button.setEnabled(True)
            self.primary_button.show()
        self._render_summary()

    def _on_version_selection_changed(self, index: int) -> None:
        value = self.version_selector.itemData(index)
        if value is None:
            self.version_selection_changed.emit(None)
        elif isinstance(value, str) and not value.startswith("__"):
            self.version_selection_changed.emit(value)
        else:
            self.version_selector.setCurrentIndex(0)

    def _request_version_history(self) -> None:
        if self._version_history_loaded or self._version_history_requested:
            return
        self._version_history_requested = True
        blocker = QSignalBlocker(self.version_selector)
        self.version_selector.clear()
        self.version_selector.addItem("最新版本", userData=None)
        self.version_selector.addItem("正在读取历史版本…", userData="__loading__")
        self._disable_version_item(1)
        self.version_selector.setCurrentIndex(0)
        del blocker
        self.version_selector.setToolTip("正在读取已核验的历史版本…")
        self.version_history_requested.emit()

    def apply_version_choices(self, choices, *, selected_version: str | None = None) -> None:
        """Replace the history menu while retaining the current selection if present."""

        menu_was_open = self._version_menu_is_open()
        blocker = QSignalBlocker(self.version_selector)
        self.version_selector.clear()
        self.version_selector.addItem("最新版本", userData=None)
        if choices is None:
            self.version_selector.addItem(
                "此来源仅提供最新版本", userData="__latest_only__"
            )
            self._disable_version_item(1)
            self.version_selector.setToolTip("此来源没有可验证的历史版本")
        elif not choices:
            self.version_selector.addItem(
                "暂无可验证的旧版本", userData="__no_history__"
            )
            self._disable_version_item(1)
            self.version_selector.setToolTip("没有找到带可信摘要且兼容的旧版本")
        else:
            for choice in choices:
                self.version_selector.addItem(choice.label, userData=choice.version)
            self.version_selector.setToolTip("选择要检查和安装的官方版本")
        selected_index = 0
        if selected_version is not None:
            for index in range(self.version_selector.count()):
                if self.version_selector.itemData(index) == selected_version:
                    selected_index = index
                    break
        self.version_selector.setCurrentIndex(selected_index)
        del blocker
        self._version_history_loaded = True
        self._version_history_requested = False
        if menu_was_open:
            self._refresh_open_version_menu()

    def set_version_history_failed(self) -> None:
        menu_was_open = self._version_menu_is_open()
        self._version_history_requested = False
        blocker = QSignalBlocker(self.version_selector)
        self.version_selector.clear()
        self.version_selector.addItem("最新版本", userData=None)
        self.version_selector.addItem(
            "读取失败，重新展开重试", userData="__load_failed__"
        )
        self._disable_version_item(1)
        self.version_selector.setCurrentIndex(0)
        del blocker
        self.version_selector.setToolTip("读取历史版本失败；可重新展开下拉框重试")
        if menu_was_open:
            self._refresh_open_version_menu()

    def reset_version_choices(self) -> None:
        self._version_menu_generation += 1
        if self._version_menu_is_open():
            self.version_selector._closeComboMenu()
        blocker = QSignalBlocker(self.version_selector)
        self.version_selector.clear()
        self.version_selector.addItem("最新版本", userData=None)
        del blocker
        self._version_history_loaded = False
        self._version_history_requested = False
        self.version_selector.setToolTip(
            "选择最新版本或已核验的历史版本；展开时读取历史版本列表"
        )

    def select_version(self, version: str | None) -> None:
        blocker = QSignalBlocker(self.version_selector)
        selected_index = 0
        if version is not None:
            for index in range(self.version_selector.count()):
                if self.version_selector.itemData(index) == version:
                    selected_index = index
                    break
        self.version_selector.setCurrentIndex(selected_index)
        del blocker

    def _disable_version_item(self, index: int) -> None:
        self.version_selector.setItemEnabled(index, False)

    def _version_menu_is_open(self) -> bool:
        selector = self.version_selector
        try:
            menu = selector.dropMenu
            return menu is not None and menu.isVisible()
        except RuntimeError:
            # QFluent Widgets can retain a deleted menu wrapper on Windows when
            # the pointer remains inside the selector after menu dismissal.
            try:
                selector.dropMenu = None
            except RuntimeError:
                pass
            return False

    def _refresh_open_version_menu(self) -> None:
        selector = self.version_selector
        if not self._version_menu_is_open():
            return
        self._version_menu_generation += 1
        generation = self._version_menu_generation
        try:
            menu = selector.dropMenu
            # WA_DeleteOnClose releases the old native popup asynchronously.
            # Opening its replacement before destruction lets Qt dismiss the
            # new popup while finishing the previous popup's cleanup.
            menu.destroyed.connect(
                lambda _object=None: QTimer.singleShot(
                    0, lambda: self._reopen_version_menu(generation)
                )
            )
            selector._closeComboMenu()
        except RuntimeError:
            try:
                selector.dropMenu = None
            except RuntimeError:
                pass
            return

    def _reopen_version_menu(self, generation: int) -> None:
        try:
            selector = self.version_selector
            if (
                generation != self._version_menu_generation
                or selector.dropMenu is not None
                or not selector.isEnabled()
                or not selector.isVisible()
            ):
                return
            # Use the base entry point so a failed load is not retried merely
            # because the already-open menu is refreshing its QAction snapshot.
            ComboBox._showComboMenu(selector)
        except RuntimeError:
            # The card may have been destroyed while the queued refresh waited.
            return

    @property
    def selected_version(self) -> str | None:
        value = self.version_selector.currentData()
        return value if isinstance(value, str) and not value.startswith("__") else None

    def set_version_selection_enabled(self, enabled: bool) -> None:
        self.version_selector.setEnabled(bool(enabled))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._render_summary()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._render_summary()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.contentLabel and event.type() in {
            QEvent.Type.Resize,
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
        }:
            self._render_summary()
        return super().eventFilter(watched, event)

    def _render_summary(self) -> None:
        """Elide only the compact row; the tooltip and details retain full facts."""

        label = self.contentLabel
        if not label.isVisible():
            display_text = self._summary_text
        else:
            width = label.contentsRect().width()
            if width <= 0:
                return
            display_text = label.fontMetrics().elidedText(
                self._summary_text, Qt.TextElideMode.ElideRight, width
            )
        if label.text() != display_text:
            label.setText(display_text)

    def _apply_progress(self, state: ComponentUpdateViewState) -> None:
        self.progress_bar.setVisible(state.show_progress)
        if state.indeterminate:
            self.progress_bar.setRange(0, 0)
            return
        self.progress_bar.setRange(0, 100)
        value = int(round(state.progress_percent or 0.0))
        if state.operation_phase is OperationPhase.COMPLETE:
            value = 100
        self.progress_bar.setValue(max(0, min(100, value)))

    @property
    def state(self) -> ComponentUpdateViewState:
        return self._state

    @property
    def component_id(self) -> str:
        return self._state.component_id

    @property
    def operation_id(self) -> str | None:
        return self._state.operation_id

    @property
    def is_installed(self) -> bool:
        return self._state.health is HealthState.AVAILABLE

    @property
    def resolution_known(self) -> bool:
        return self._state.health is not None

__all__ = ("ComponentUpdateCard",)
