"""按翻译、术语、字幕检查、导出及应用配置组织设置。"""

from __future__ import annotations

from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QScrollBar,
    QShortcut,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CheckBox,
    ComboBox,
    FluentIcon,
    LineEdit,
    PushButton,
    RadioButton,
    SettingCardGroup,
    SettingCard,
    SpinBox,
    SwitchButton,
)

from subforge_app.accent_colors import ACCENT_PRESETS
from subforge_app.translator import CTX_REVISION_DISABLED, CTX_REVISION_FORCE_ALL
from subforge_app.user_settings import (
    RESUME_CONFIG_CHANGE_ASK,
    RESUME_CONFIG_CHANGE_CONTINUE,
    RESUME_CONFIG_CHANGE_RETRANSLATE,
)
from gui.animated_visibility import motion_reduced
from gui.api_settings_form import ApiSettingsForm
from gui.directional_stacked_widget import DirectionalStackedWidget
from gui.fluent_theme import apply_page_title_style
from gui.design_tokens import (
    PAGE_CONTENT_MARGINS,
    PAGE_SECTION_SPACING,
    SETTINGS_CONTENT_MAX_WIDTH,
)
from gui.components.settings_navigation import SettingsNavigation
from core.llm.types import resolved_backup_provider
from gui.pages.terms_page import (
    build_glossary_group,
    build_proper_noun_group,
    build_subtitle_check_group,
    build_term_preset_group,
    refresh_hunspell_dictionary_controls,
)
from gui.pages.components_settings_page import (
    BUILD_CHUNKS as COMPONENT_BUILD_CHUNKS,
    ComponentsSettingsPage,
)
from gui.preview_appearance_flyout import PREVIEW_DENSITY
from gui.accent_color_picker import AccentColorPicker
from gui.appearance_presets import APPEARANCE_PRESETS
from gui.setting_cards import setting_card, wrap_setting_card_text
from gui.components.responsive_widgets import ResponsiveFlowLayout
from gui.line_icons import LineIcon

#: 「每次请求的上限」这一项的单位跟着切分方式走，光看数字说明不了任何事。
SPLIT_MODE_SUFFIXES = (" tokens", " 字符", " 条")


def _responsive_control_flow(widget: QWidget) -> ResponsiveFlowLayout:
    layout = ResponsiveFlowLayout(
        widget, horizontal_spacing=8, vertical_spacing=6
    )
    layout.setContentsMargins(0, 0, 0, 0)
    policy = widget.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Expanding)
    policy.setVerticalPolicy(QSizePolicy.Preferred)
    policy.setHeightForWidth(True)
    widget.setSizePolicy(policy)
    widget.setMinimumWidth(0)
    return layout


def _first_heading(widget: QWidget):
    """按布局显示顺序找内容最上方的标题，返回 ``(标签, 所属分组或 None)``。

    第一个可见内容是 SettingCardGroup 时取它的分组标题；是普通 QLabel（卡片
    自带的小标题）时取该标签；先遇到其他控件说明顶部没有标题，返回 None。
    """
    if isinstance(widget, SettingCardGroup):
        return widget.titleLabel, widget
    if isinstance(widget, QLabel):
        return widget, None
    if isinstance(widget, QScrollArea):
        inner = widget.widget()
        return _first_heading(inner) if inner is not None else None
    layout = widget.layout()
    found = _first_heading_in_layout(layout) if layout is not None else _NO_WIDGET
    return None if found is _NO_WIDGET else found


#: 布局里没有任何可见控件（只有间距）时的哨兵，与“顶部不是标题”的 None 区分。
_NO_WIDGET = object()


def _first_heading_in_layout(layout):
    for index in range(layout.count()):
        item = layout.itemAt(index)
        child = item.widget()
        if child is not None:
            # 刚进布局的无父控件要等事件循环才显示（_q_showIfNotHidden），
            # 只有被明确隐藏的才算不在页面上。
            if not (child.isHidden() and child.testAttribute(Qt.WA_WState_ExplicitShowHide)):
                return _first_heading(child)
        elif item.layout() is not None:
            found = _first_heading_in_layout(item.layout())
            if found is not _NO_WIDGET:
                return found
    return _NO_WIDGET


def _outer_scroll_areas(page: QWidget) -> list[QScrollArea]:
    """子项自身或其最外层的滚动区（语音子页自带滚动区，外面只套普通容器）。"""
    if isinstance(page, QScrollArea):
        return [page]
    areas = []
    for area in page.findChildren(QScrollArea):
        parent = area.parentWidget()
        while parent is not None and parent is not page and not isinstance(parent, QScrollArea):
            parent = parent.parentWidget()
        if parent is page:
            areas.append(area)
    return areas

#: 左侧导航：(分组标题, ((routeKey, 导航文字, 建内容的方法名), ...))。
#: routeKey 同时是右侧内容容器的 objectName。
NAV_GROUPS = (
    ("翻译", (
        ("api", "模型与接口", "_build_api_tab"),
        ("translate", "翻译请求", "_build_translate_tab"),
        ("terms", "术语与专名", "_build_terms_tab"),
        ("postprocess", "排版与检查", "_build_postprocess_tab"),
        ("output", "导出", "_build_output_tab"),
    )),
    ("语音转字幕", (
        ("speech-engine", "转录引擎", "_build_speech_engine_tab"),
        ("speech-whisper", "Whisper 识别", "_build_speech_subpage_tab"),
        ("speech-quality", "Whisper 质量处理", "_build_speech_subpage_tab"),
        ("speech-advanced", "Whisper 高级参数", "_build_speech_subpage_tab"),
        ("speech-qwen-asr", "Qwen ASR", "_build_speech_subpage_tab"),
        ("speech-qwen-align", "Qwen 对齐", "_build_speech_subpage_tab"),
        ("speech-auto-import", "自动导入", "_build_speech_subpage_tab"),
    )),
    ("在线视频与投稿", (
        ("online-download", "在线视频下载", "_build_online_download_tab"),
        ("bili-account", "B 站账号", "_build_bili_account_tab"),
        ("bili-templates", "投稿模板与标签组", "_build_bili_templates_tab"),
        ("bili-recommend", "投稿推荐", "_build_bili_recommend_tab"),
    )),
    ("应用", (
        ("components", "工具与组件", None),
        ("appearance", "外观", "_build_appearance_tab"),
        ("appearance-material", "背景与材质", "_build_appearance_material_tab"),
    )),
)
TAB_SPECS = tuple(spec for _, specs in NAV_GROUPS for spec in specs)

#: 设置子项 → WhisperTranscribePage.take_settings_subpages() 的 route_key。
SPEECH_SUBPAGE_ROUTES = {
    "speech-whisper": "settings",
    "speech-quality": "quality",
    "speech-advanced": "advanced",
    "speech-qwen-asr": "qwen-settings",
    "speech-qwen-align": "text-settings",
    "speech-auto-import": "auto-import",
}
SPEECH_ROUTES = frozenset({"speech-engine", *SPEECH_SUBPAGE_ROUTES})

#: 「背景与材质」两张卡的说明。窗口按当前状态在下一行追加动态状态
#: （`MainWindow._sync_window_transparency_status`），说明本身保持不变。
WINDOW_TRANSPARENCY_CARD_HINT = "图片或 Windows 11 Acrylic；关闭后保留细调值"
WINDOW_BACKGROUND_IMAGE_CARD_HINT = "原位读取，不复制；优先于 Acrylic"

#: 语音子页嵌进设置页后，顶部与内容头同义的分组标题。子页属于语音转字幕页，
#: 设置页只隐藏这几个标题标签；分组对象、名称与「收起」按钮都保留。
SPEECH_REPEATED_HEADINGS = {
    "speech-whisper": "Whisper 识别与输出",
    "speech-quality": "质量处理",
    "speech-qwen-asr": "Qwen ASR 参数",
    "speech-qwen-align": "Qwen 对齐与字幕时间",
    "speech-auto-import": "自动化设置",
}

#: 延迟补建时的步骤序列，交给 `gui/main_window.py` 的 `_STARTUP_STEPS` 展开。
#:
#: 每栏两步：先造内容，再 "<栏>:attach" 挂进分栏容器。挂载那一下要把整棵子树
#: reparent 进 QScrollArea 并 polish 一遍，跟造控件本身量级相当，合成一步的话
#: 「模型与接口」这类大栏单步就要 0.23 秒。组件栏不走内容步，改按
#: `ComponentsSettingsPage.BUILD_CHUNKS` 挂完空壳再逐块填。
BUILD_STEPS = tuple(
    step
    for key, _, _ in TAB_SPECS
    for step in (
        tuple(f"components:{chunk}" for chunk in COMPONENT_BUILD_CHUNKS)
        if key == "components"
        else (key, f"{key}:attach")
    )
)


class SettingsPage(QWidget):
    """设置导航页。"""

    def __init__(
        self,
        parent=None,
        *,
        component_service_factory=None,
        component_resolver=None,
    ):
        super().__init__(parent)
        self.setObjectName("settingsInterface")
        self._component_service_factory = component_service_factory
        self._component_resolver = component_resolver

    def build(self, main_window) -> None:
        """一次建完整页。延迟启动改走 `build_shell` / `build_step` / `finish_build`。"""
        self.build_shell()
        for step in BUILD_STEPS:
            self.build_step(main_window, step)
        self.finish_build()

    def build_shell(self) -> None:
        """左侧分类导航 + 右侧内容；每个子项由 build_step 独立补建。"""
        self._pending_tabs: dict[str, QWidget] = {}
        self._groups_added: set[str] = set()
        self._speech_subpages: dict[str, QWidget] = {}
        self._speech_save_button = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*PAGE_CONTENT_MARGINS)
        outer.setSpacing(PAGE_SECTION_SPACING)
        title = QLabel("设置", self)
        title.setObjectName("settingsTitle")
        apply_page_title_style(title)
        outer.addWidget(title)

        body = QHBoxLayout()
        body.setSpacing(16)
        self.navigation = SettingsNavigation(self)
        body.addWidget(self.navigation)
        content = QVBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(PAGE_SECTION_SPACING)
        header = QHBoxLayout()
        self.content_title = QLabel(self)
        self.content_title.setObjectName("settingsContentTitle")
        # 子项名是右侧内容的主标题：与翻译页页标题同级（22/600），强于下方
        # SettingCardGroup 的 20 px 常规字重分组标题。
        apply_page_title_style(self.content_title)
        header.addWidget(self.content_title)
        header.addStretch(1)
        self._header_actions = QHBoxLayout()
        header.addLayout(self._header_actions)
        content.addLayout(header)
        # 子项之间用与主页面相同的快照过渡切换（顺序决定方向）；currentWidget /
        # count / setCurrentWidget 语义与普通 QStackedWidget 一致，动画只是视觉。
        self.stack = DirectionalStackedWidget(self)
        self.stack.setAttribute(Qt.WA_StyledBackground, False)
        for widget in (self.stack, self.stack.view):
            widget.setMinimumWidth(0)
            widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        content.addWidget(self.stack, 1)
        body.addLayout(content, 1)
        outer.addLayout(body, 1)

        # 键盘：Tab 从导航直接进右侧第一个控件；Ctrl+PgDown / Ctrl+PgUp 换子项。
        self.navigation.focus_widget().installEventFilter(self)
        self.next_route_shortcut = QShortcut(QKeySequence("Ctrl+PgDown"), self)
        self.previous_route_shortcut = QShortcut(QKeySequence("Ctrl+PgUp"), self)
        for shortcut, step in ((self.next_route_shortcut, 1), (self.previous_route_shortcut, -1)):
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda step=step: self._step_route(step))

    def eventFilter(self, watched, event) -> bool:
        if (
            watched is self.navigation.focus_widget()
            and event.type() == QEvent.KeyPress
            and event.key() == Qt.Key_Tab
            and event.modifiers() == Qt.NoModifier
            and self.focus_current_content()
        ):
            return True
        return super().eventFilter(watched, event)

    def focus_current_content(self) -> bool:
        """把焦点交给当前子项里位置最靠上（同一行取最左）的可聚焦控件。"""
        # 过渡中新页面还是隐藏的快照层；先落定，才能找到真正可聚焦的控件。
        self.stack.finishTransition()
        page = self.stack.currentWidget()
        if page is None:
            return False
        candidates = [
            widget for widget in page.findChildren(QWidget)
            if widget.isVisible() and widget.isEnabled()
            and widget.focusPolicy() & Qt.TabFocus
            and not isinstance(widget, (QScrollArea, QScrollBar))
            and widget.focusProxy() is None
        ]
        if not candidates:
            return False
        first = min(candidates, key=lambda widget: (
            widget.mapTo(page, QPoint(0, 0)).y(), widget.mapTo(page, QPoint(0, 0)).x()
        ))
        first.setFocus(Qt.TabFocusReason)
        return True

    def _step_route(self, step: int) -> None:
        focused = QApplication.focusWidget()
        had_content_focus = focused is not None and self.stack.isAncestorOf(focused)
        if self.navigation.move_route(step) and had_content_focus:
            # 原来有焦点的控件随旧子项隐藏了，落回导航，方向键与快捷键都能接着用。
            self.navigation.focus_widget().setFocus(Qt.ShortcutFocusReason)

    def build_step(self, main_window, step: str) -> None:
        """执行 :data:`BUILD_STEPS` 里的一步。

        分栏在 "<栏>:attach" 那一步才进容器，所以 `BUILD_STEPS` 的顺序就是分栏
        从左到右的顺序，中途插一步都会挪位置。组件栏反过来：空壳先占好位置，
        内容随后逐块填。
        """
        key, _, chunk = step.partition(":")
        spec = next((item for item in TAB_SPECS if item[0] == key), None)
        if spec is None:
            raise KeyError(step)
        _, title, builder = spec
        if key == "components":
            if not hasattr(self, "components_page"):
                self._add_tab(key, title, self._build_components_tab(main_window, key))
            self.components_page.build_chunk(chunk)
        elif chunk == "attach":
            self._add_tab(key, title, self._pending_tabs.pop(key))
        else:
            self._pending_tabs[key] = getattr(self, builder)(main_window, key)

    def finish_build(self) -> None:
        """所有子项建成后接线，默认显示模型与接口。"""
        self.components_page.finish_build()
        for key, title, _ in TAB_SPECS:
            if key not in SPEECH_SUBPAGE_ROUTES:
                self._hide_repeated_heading(key, title)
        for key, heading in SPEECH_REPEATED_HEADINGS.items():
            self._hide_speech_heading(key, heading)
        self.navigation.routeChanged.connect(self._show_route)
        self.navigation.set_current_route("api")
        self._show_route("api")

    def _hide_repeated_heading(self, key: str, title: str) -> None:
        """内容里第一个标题与子项同名时只隐藏它；分组对象与名称保持不变。

        内容头已经显示子项名，再紧跟一个同名分组标题只是重复。语音子页属于
        语音转字幕页，这里不碰它们自己的标题。
        """
        page = self.findChild(QWidget, key)
        heading = _first_heading(page) if page is not None else None
        if heading is None:
            return
        label, group = heading
        if label.text().replace(" ", "") != title.replace(" ", ""):
            return
        self._hide_group_heading(label, group)

    def _hide_speech_heading(self, key: str, heading: str) -> None:
        """语音子页的同义分组标题：内容头已写明子项名，只隐藏标题标签。"""
        page = self.findChild(QWidget, key)
        if page is None:
            return
        for group in page.findChildren(SettingCardGroup):
            if group.titleLabel.text() == heading:
                self._hide_group_heading(group.titleLabel, group)
                return

    @staticmethod
    def _hide_group_heading(label: QLabel, group: SettingCardGroup | None) -> None:
        label.hide()
        if group is None or getattr(group, "toggleButton", None) is not None:
            # 可收起的分组标题行还留着「收起」按钮，下方间隔照旧。
            return
        # 标题下方固定 12 px 间隔，标题隐藏后它会变成卡片上方的空档。
        spacer = group.vBoxLayout.itemAt(1)
        if spacer is not None and spacer.spacerItem() is not None:
            spacer.spacerItem().changeSize(0, 0)
            group.vBoxLayout.invalidate()

    def show_route(self, key: str) -> None:
        self.navigation.set_current_route(key)

    def finish_transitions(self) -> None:
        """主题或背景刷新前落定子项过渡，别让旧主题的快照留在屏幕上。"""
        stack = getattr(self, "stack", None)
        if stack is not None:
            stack.finishTransition()

    def _show_route(self, key: str) -> None:
        page = self.findChild(QWidget, key)
        if page is None:
            return
        # 换子项后从顶部看起；只动滚动位置，各子项内部的展开状态保持不变。
        for area in _outer_scroll_areas(page):
            area.verticalScrollBar().setValue(0)
        # 减少动态效果时直接切换；否则按路由顺序做短距离快照过渡。
        self.stack.setAnimationEnabled(not motion_reduced(self))
        self.stack.setCurrentWidget(page)
        self.content_title.setText(next(title for route, title, _ in TAB_SPECS if route == key))
        if self._speech_save_button is not None:
            self._speech_save_button.setVisible(key in SPEECH_ROUTES)

    # ------------------------------------------------------------ 子项骨架

    def _add_tab(self, key: str, title: str, content: QWidget) -> None:
        if isinstance(content, QScrollArea) or (
            key in SPEECH_SUBPAGE_ROUTES and content.findChild(QScrollArea) is not None
        ):
            # 子页自己的 objectName 属于跨页接口，不随设置路由改名。
            # Whisper 高级参数是 QWidget 内含滚动区，也保留它自己的滚动边界。
            page = QWidget()
            page.setObjectName(key)
            layout = QVBoxLayout(page)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(content)
            content.show()
        else:
            page = QScrollArea()
            page.setObjectName(key)
            page.setWidgetResizable(True)
            page.setFrameShape(QFrame.NoFrame)
            page.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            viewport_content = QWidget()
            row = QHBoxLayout(viewport_content)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(0)
            holder = QWidget()
            holder.setMaximumWidth(SETTINGS_CONTENT_MAX_WIDTH)
            holder_layout = QVBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 12, 0)
            holder_layout.setSpacing(16)
            holder_layout.addWidget(content)
            content.show()
            holder_layout.addStretch(1)
            row.addWidget(holder, 1)
            row.addStretch(0)
            page.setWidget(viewport_content)
        self.stack.addWidget(page)
        for group, specs in NAV_GROUPS:
            if any(route == key for route, _, _ in specs):
                if group not in self._groups_added:
                    # 只展开第一组（含默认的「模型与接口」），其余分类折叠待用。
                    self.navigation.add_group(group, expanded=not self._groups_added)
                    self._groups_added.add(group)
                break
        self.navigation.add_route(key, title)

    @staticmethod
    def _stack_groups(*groups: QWidget) -> QWidget:
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        for group in groups:
            layout.addWidget(group)
        return holder

    # ---------------------------------------------------------- 模型与接口

    def _build_api_tab(self, main_window, key: str) -> QWidget:
        main_window.api_settings_form = ApiSettingsForm(main_window.api_config)
        main_window.api_settings_form.connection_check_card.config_changed.connect(
            main_window._on_api_config_changed
        )
        main_window._api_check_provider_selection = (
            main_window.api_config.provider,
            resolved_backup_provider(main_window.api_config),
        )
        main_window.api_settings_form.config_changed.connect(
            main_window._on_api_config_changed
        )
        return main_window.api_settings_form

    # -------------------------------------------------------------- 翻译

    def _build_translate_tab(self, main_window, key: str) -> QWidget:
        # 函数内导入：反过来 `gui.main_window` 要在模块层拿本模块的 BUILD_STEPS 拼
        # 启动步骤表，两边在模块层互相 import 会成环。这是本模块对主窗口的唯一依赖。
        from gui.main_window import LANGUAGES

        progress = SettingCardGroup("断点续译")
        main_window.chk_translation_resume_enabled = CheckBox("开启")
        main_window.chk_translation_resume_enabled.setChecked(True)
        progress.addSettingCard(
            setting_card(
                FluentIcon.HISTORY,
                "保存翻译进度",
                "重启后可继续；关闭不删除已有断点",
                main_window.chk_translation_resume_enabled,
            )
        )

        queue = SettingCardGroup("请求")

        main_window.batch_thread_spin = SpinBox()
        main_window.batch_thread_spin.setRange(1, 16)
        main_window.batch_thread_spin.setValue(2)
        main_window.batch_thread_spin.setSuffix(" 个请求")
        queue.addSettingCard(
            setting_card(
                FluentIcon.SPEED_MEDIUM,
                "同时 API 请求数",
                "所有字幕文件共用",
                main_window.batch_thread_spin,
                width=160,
            )
        )

        language = SettingCardGroup("语言")

        main_window.source_lang_combo = main_window._make_editable_combo(["Auto", *LANGUAGES])
        main_window.source_lang_combo.setCurrentText("English")
        main_window.source_lang_combo.setToolTip("Auto 为自动识别，可直接输入其他语言")
        language.addSettingCard(
            setting_card(
                FluentIcon.LANGUAGE,
                "原文语言",
                "",
                main_window.source_lang_combo,
                width=260,
            )
        )

        main_window.target_lang_combo = main_window._make_editable_combo(LANGUAGES)
        main_window.target_lang_combo.setCurrentText("Simplified Chinese")
        main_window.target_lang_combo.setToolTip("可直接输入列表外的语言")
        language.addSettingCard(
            setting_card(
                FluentIcon.LANGUAGE,
                "译文语言",
                "",
                main_window.target_lang_combo,
                width=260,
            )
        )

        request = SettingCardGroup("分批与上下文")

        main_window.batch_mode_combo = ComboBox()
        main_window.batch_mode_combo.addItems(
            ["按预估 tokens", "按字符数", "按字幕条数"]
        )
        main_window.batch_mode_combo.setCurrentIndex(2)
        request.addSettingCard(
            setting_card(
                FluentIcon.TILES,
                "字幕分批方式",
                "",
                main_window.batch_mode_combo,
                width=200,
            )
        )

        main_window.batch_limit_spin = SpinBox()
        main_window.batch_limit_spin.setRange(1, 100000)
        main_window.batch_limit_spin.setValue(25)
        request.addSettingCard(
            setting_card(
                FluentIcon.UNIT,
                "每次请求的上限",
                "批次越小越少漏译，请求次数越多",
                main_window.batch_limit_spin,
                width=170,
            )
        )

        main_window.context_size_spin = SpinBox()
        main_window.context_size_spin.setRange(0, 100)
        main_window.context_size_spin.setValue(4)
        main_window.context_size_spin.setSuffix(" 条")
        request.addSettingCard(
            setting_card(
                FluentIcon.SCROLL,
                "附带的上下文条数",
                "前后各附带的字幕条数；0 为不附带",
                main_window.context_size_spin,
                width=170,
            )
        )

        main_window.context_revision_combo = ComboBox()
        main_window.context_revision_combo.addItem(
            "不重译", userData=CTX_REVISION_DISABLED
        )
        main_window.context_revision_combo.addItem(
            "重译", userData=CTX_REVISION_FORCE_ALL
        )
        main_window.context_revision_combo.setCurrentIndex(1)
        main_window.context_revision_combo.setToolTip(
            "不重译：上文译文只作参考。重译：把紧邻上文当成未翻译内容一起再译一遍，"
            "衔接更自然，但每次请求的输出量翻倍"
        )
        request.addSettingCard(
            setting_card(
                FluentIcon.HISTORY,
                "重译紧邻的上文",
                "衔接更自然，输出量约翻倍",
                main_window.context_revision_combo,
                width=170,
            )
        )

        duplicates = SettingCardGroup("重复字幕")
        main_window.chk_skip_duplicate_subtitles = CheckBox("开启")
        main_window.chk_skip_duplicate_subtitles.setChecked(True)
        duplicates.addSettingCard(
            setting_card(
                FluentIcon.SYNC,
                "跳过连续重复字幕",
                "只译代表字幕，其余复用译文",
                main_window.chk_skip_duplicate_subtitles,
            )
        )
        main_window.duplicate_subtitle_threshold_spin = SpinBox()
        main_window.duplicate_subtitle_threshold_spin.setRange(1, 1000)
        main_window.duplicate_subtitle_threshold_spin.setValue(10)
        main_window.duplicate_subtitle_threshold_spin.setSuffix(" 条")
        main_window.duplicate_subtitle_threshold_spin.setToolTip(
            "连续相同字幕数量超过此值时触发整段译文复用；例如设为 10 时，连续 11 条或更多相同字幕会触发"
        )
        duplicates.addSettingCard(
            setting_card(
                FluentIcon.COPY,
                "连续重复阈值",
                "连续条数超过此值时触发",
                main_window.duplicate_subtitle_threshold_spin,
                width=150,
            )
        )
        main_window.chk_skip_duplicate_subtitles.toggled.connect(
            main_window.duplicate_subtitle_threshold_spin.setEnabled
        )

        main_window.chk_force_json = CheckBox("开启")
        main_window.chk_force_json.setChecked(True)
        queue.addSettingCard(
            setting_card(
                FluentIcon.CODE,
                "要求模型返回 JSON",
                "关闭后按纯文本解析",
                main_window.chk_force_json,
            )
        )

        main_window.chk_auto_retry = CheckBox("开启")
        main_window.chk_auto_retry.setChecked(True)
        queue.addSettingCard(
            setting_card(
                FluentIcon.SYNC,
                "失败自动重试",
                "",
                main_window.chk_auto_retry,
            )
        )

        main_window.chk_low_cost_mode = CheckBox("开启")
        main_window.chk_low_cost_mode.setChecked(True)
        queue.addSettingCard(
            setting_card(
                FluentIcon.MINIMIZE,
                "低成本模式",
                "本地小模型不建议开启",
                main_window.chk_low_cost_mode,
            )
        )

        main_window.resume_config_change_combo = ComboBox()
        main_window.resume_config_change_combo.addItem(
            "每次询问", userData=RESUME_CONFIG_CHANGE_ASK
        )
        main_window.resume_config_change_combo.addItem(
            "总是继续", userData=RESUME_CONFIG_CHANGE_CONTINUE
        )
        main_window.resume_config_change_combo.addItem(
            "先重译整篇", userData=RESUME_CONFIG_CHANGE_RETRANSLATE
        )
        progress.addSettingCard(
            setting_card(
                FluentIcon.UPDATE,
                "续译遇到配置变化时",
                "",
                main_window.resume_config_change_combo,
                width=170,
            )
        )

        main_window.batch_mode_combo.currentIndexChanged.connect(
            main_window._on_batch_mode_changed
        )
        # 上限的单位跟着切分方式走：不换 suffix 的话「25」既可能是条也可能是 token。
        main_window.batch_mode_combo.currentIndexChanged.connect(
            lambda *_: self._sync_split_limit_suffix(main_window)
        )
        self._sync_split_limit_suffix(main_window)

        content = self._stack_groups(language, request, queue, duplicates, progress)
        # 分组重排后，控件创建顺序与显示顺序不再一致；Tab 顺序按显示顺序走。
        tab_order = [
            main_window.source_lang_combo,
            main_window.target_lang_combo,
            main_window.batch_mode_combo,
            main_window.batch_limit_spin,
            main_window.context_size_spin,
            main_window.context_revision_combo,
            main_window.batch_thread_spin,
            main_window.chk_force_json,
            main_window.chk_auto_retry,
            main_window.chk_low_cost_mode,
            main_window.chk_skip_duplicate_subtitles,
            main_window.duplicate_subtitle_threshold_spin,
            main_window.chk_translation_resume_enabled,
            main_window.resume_config_change_combo,
        ]
        for previous, current in zip(tab_order, tab_order[1:]):
            QWidget.setTabOrder(previous, current)
        return content

    @staticmethod
    def _sync_split_limit_suffix(main_window) -> None:
        index = main_window.batch_mode_combo.currentIndex()
        main_window.batch_limit_spin.setSuffix(
            SPLIT_MODE_SUFFIXES[index] if 0 <= index < len(SPLIT_MODE_SUFFIXES) else ""
        )

    # -------------------------------------------------------------- 术语

    def _build_terms_tab(self, main_window, key: str) -> QWidget:
        """卡片本体在 :mod:`gui.pages.terms_page`，这里只负责排版。"""
        return self._stack_groups(
            build_term_preset_group(main_window),
            build_glossary_group(main_window),
            build_proper_noun_group(main_window),
        )

    # -------------------------------------------------------- 排版与检查

    def _build_postprocess_tab(self, main_window, key: str) -> QWidget:
        wrap = SettingCardGroup("换行")

        main_window.wrap_mode_group = QButtonGroup(main_window)
        main_window.radio_sys_wrap = RadioButton("由系统排版")
        main_window.radio_keep_wrap = RadioButton("保留模型换行")
        main_window.radio_sys_wrap.setChecked(True)
        main_window.wrap_mode_group.addButton(main_window.radio_sys_wrap)
        main_window.wrap_mode_group.addButton(main_window.radio_keep_wrap)
        wrap.addSettingCard(
            setting_card(
                FluentIcon.ALIGNMENT,
                "换行来源",
                "保留模型换行时，下面两项不生效",
                main_window.radio_sys_wrap,
                main_window.radio_keep_wrap,
            )
        )

        main_window.target_chars_spin = SpinBox()
        main_window.target_chars_spin.setRange(6, 40)
        main_window.target_chars_spin.setValue(18)
        main_window.target_chars_spin.setSuffix(" 字符")
        wrap.addSettingCard(
            setting_card(
                FluentIcon.LAYOUT,
                "每行目标字符数",
                "中日韩字符计 1，英文数字计 0.5",
                main_window.target_chars_spin,
                width=170,
            )
        )

        main_window.hard_max_chars_spin = SpinBox()
        main_window.hard_max_chars_spin.setRange(8, 60)
        main_window.hard_max_chars_spin.setValue(22)
        main_window.hard_max_chars_spin.setSuffix(" 字符")
        wrap.addSettingCard(
            setting_card(
                FluentIcon.FIT_PAGE,
                "每行最大字符数",
                "不小于目标字符数",
                main_window.hard_max_chars_spin,
                width=170,
            )
        )

        punctuation = SettingCardGroup("标点")

        main_window.chk_remove_terminal_period = CheckBox("开启")
        main_window.chk_remove_terminal_period.setChecked(True)
        punctuation.addSettingCard(
            setting_card(
                FluentIcon.QUICK_NOTE,
                "删除译文句末的句号",
                "仅删单个「。」或「.」，只影响新译字幕",
                main_window.chk_remove_terminal_period,
            )
        )

        main_window.radio_sys_wrap.toggled.connect(
            lambda checked: (
                main_window.target_chars_spin.setEnabled(checked),
                main_window.hard_max_chars_spin.setEnabled(checked),
            )
        )
        main_window.target_chars_spin.valueChanged.connect(
            main_window._on_post_process_settings_changed
        )
        main_window.hard_max_chars_spin.valueChanged.connect(
            main_window._on_post_process_settings_changed
        )
        main_window.radio_keep_wrap.toggled.connect(
            main_window._on_post_process_settings_changed
        )

        return self._stack_groups(
            wrap,
            punctuation,
            build_subtitle_check_group(main_window),
        )

    # ---------------------------------------------------------- 文件导出

    def _build_output_tab(self, main_window, key: str) -> QWidget:
        export = SettingCardGroup("导出")

        main_window.batch_output_edit = LineEdit()
        main_window.batch_output_edit.setReadOnly(True)
        main_window.batch_output_edit.setPlaceholderText(
            "源文件所在目录"
        )
        main_window.btn_batch_output_browse = PushButton("选择...")
        main_window._cap_button(main_window.btn_batch_output_browse, 100)
        main_window.btn_batch_output_browse.clicked.connect(
            main_window._on_batch_output_browse
        )
        export.addSettingCard(
            setting_card(
                FluentIcon.FOLDER,
                "批量输出目录",
                "",
                main_window.batch_output_edit,
                main_window.btn_batch_output_browse,
            )
        )
        main_window.batch_output_edit.setFixedWidth(300)

        main_window.chk_auto_export = CheckBox("开启")
        main_window.chk_auto_export.setChecked(True)
        export.addSettingCard(
            setting_card(
                FluentIcon.SAVE,
                "翻译完成后自动导出",
                "",
                main_window.chk_auto_export,
            )
        )

        main_window.chk_pack_export = CheckBox("开启")
        main_window.chk_pack_export.setChecked(True)
        main_window.chk_pack_export.setToolTip(
            "当批量导出时，将译文保存到源文件同名子目录，并将输出目录内同名的视频、字幕等文件移入其中；"
            "自动导出也按此规则处理。单文件手动导出按所选路径保存。"
        )
        export.addSettingCard(
            setting_card(
                FluentIcon.ZIP_FOLDER,
                "按源文件名建子目录",
                "批量与自动导出时，译文与同名视频放入子目录",
                main_window.chk_pack_export,
            )
        )

        main_window.chk_translate_filename = CheckBox("开启")
        main_window.chk_translate_filename.setChecked(True)
        main_window.chk_translate_filename.setToolTip(
            "由视频投稿的‘翻译后标题’提供译名，导出为「{译名}_{原文件名}.srt」；"
            "关闭或无可用译名时使用「译文_{原文件名}.srt」"
        )
        export.addSettingCard(
            setting_card(
                FluentIcon.TAG,
                "使用视频投稿译名导出",
                "文件名为「译名_原文件名.srt」",
                main_window.chk_translate_filename,
            )
        )

        return self._stack_groups(export)

    # --------------------------------------------------------- 语音与字幕

    def _build_speech_engine_tab(self, main_window, key: str) -> QWidget:
        """Move the existing engine controls; keep task serialization unchanged."""
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(PAGE_SECTION_SPACING)
        page = getattr(main_window, "whisper_transcribe_page", None)
        if page is None:
            layout.addWidget(self._unavailable_notice("语音转字幕页尚未就绪"))
            return holder
        self._speech_subpages = {
            route: subpage for route, _, subpage in page.take_settings_subpages()
        }
        backend = page.speech_backend_settings
        engine_row = QHBoxLayout()
        engine_label = QLabel("视频转录引擎")
        engine_label.setBuddy(backend.engine_combo)
        backend.engine_combo.setAccessibleName("视频转录引擎")
        engine_row.addWidget(engine_label)
        engine_row.addWidget(backend.engine_combo, 1)
        engine_row.addStretch()
        layout.addLayout(engine_row)
        backend.group.hide()
        footer = QHBoxLayout()
        footer.addWidget(backend.component_status_label, 1)
        backend.component_page_button.setText("组件管理")
        footer.addWidget(backend.component_page_button)
        layout.addLayout(footer)
        backend.status_group.hide()
        self._speech_save_button = page.save_btn
        self._header_actions.addWidget(page.save_btn)
        page.save_btn.show()
        QWidget.setTabOrder(backend.engine_combo, backend.component_page_button)
        return holder

    def _build_speech_subpage_tab(self, main_window, key: str) -> QWidget:
        page = self._speech_subpages.get(SPEECH_SUBPAGE_ROUTES[key])
        if page is not None:
            return page
        return self._stack_groups(self._unavailable_notice("语音转字幕页尚未就绪"))

    @staticmethod
    def _unavailable_notice(text: str) -> QLabel:
        notice = QLabel(text)
        notice.setProperty("muted", True)
        notice.setWordWrap(True)
        return notice

    # ---------------------------------------------------------- 工具与组件

    # --------------------------------------------------------- 视频下载与投稿

    def _build_online_download_tab(self, main_window, key: str) -> QWidget:
        page = getattr(main_window, "online_video_page", None)
        if page is None:
            return self._stack_groups(self._unavailable_notice("在线视频页尚未就绪"))
        card = page.take_auth_card()
        card.show()
        return self._stack_groups(card)

    def _build_bili_account_tab(self, main_window, key: str) -> QWidget:
        page = getattr(main_window, "bili_upload_page", None)
        if page is None:
            return self._stack_groups(self._unavailable_notice("视频投稿页尚未就绪"))
        card = page.take_account_card()
        card.show()
        return self._stack_groups(card)

    def _build_bili_templates_tab(self, main_window, key: str) -> QWidget:
        page = getattr(main_window, "bili_upload_page", None)
        if page is None:
            return self._stack_groups(self._unavailable_notice("视频投稿页尚未就绪"))
        form = page.take_templates_form()
        form.show()
        return self._stack_groups(form)

    def _build_bili_recommend_tab(self, main_window, key: str) -> QWidget:
        recommendations = SettingCardGroup("投稿推荐")
        main_window.chk_bili_auto_category_recommendation = CheckBox("开启")
        main_window.chk_bili_auto_category_recommendation.setChecked(True)
        recommendations.addSettingCard(
            setting_card(
                FluentIcon.SEND,
                "自动推荐投稿分区",
                "稿件有标题后，自动请求一次分区建议",
                main_window.chk_bili_auto_category_recommendation,
            )
        )
        main_window.chk_bili_auto_tag_recommendation = CheckBox("开启")
        main_window.chk_bili_auto_tag_recommendation.setChecked(True)
        recommendations.addSettingCard(
            setting_card(
                FluentIcon.TAG,
                "自动推荐投稿标签",
                "稿件有标题后，自动请求一次标签建议",
                main_window.chk_bili_auto_tag_recommendation,
            )
        )
        main_window.chk_bili_compact_recommendation_prompt = CheckBox("开启")
        main_window.chk_bili_compact_recommendation_prompt.setChecked(True)
        recommendations.addSettingCard(
            setting_card(
                FluentIcon.MINIMIZE,
                "压缩推荐系统提示词",
                "小模型可关闭以使用完整约束",
                main_window.chk_bili_compact_recommendation_prompt,
            )
        )
        main_window.chk_bili_auto_category_recommendation.toggled.connect(
            main_window._on_bili_recommendation_settings_changed
        )
        main_window.chk_bili_auto_tag_recommendation.toggled.connect(
            main_window._on_bili_recommendation_settings_changed
        )
        main_window.chk_bili_compact_recommendation_prompt.toggled.connect(
            main_window._on_bili_recommendation_settings_changed
        )
        return self._stack_groups(recommendations)

    def _build_components_tab(self, main_window, key: str) -> QWidget:
        """只造空壳；内容由 `build_step` 按 `BUILD_CHUNKS` 逐块补。"""
        self.components_page = ComponentsSettingsPage(
            main_window,
            service_factory=self._component_service_factory,
            resolver=self._component_resolver,
            parent=self,
            defer_build=True,
        )
        self.components_page.component_installed.connect(
            lambda component_id: (
                refresh_hunspell_dictionary_controls(main_window)
                if component_id.startswith("hunspell:")
                else None
            )
        )
        settings_changed = getattr(
            main_window, "_on_component_update_settings_changed", None
        )
        if callable(settings_changed):
            self.components_page.component_update_settings_changed.connect(
                settings_changed
            )
        bili_upload_page = getattr(main_window, "bili_upload_page", None)
        refresh_component_paths = getattr(
            bili_upload_page, "refresh_component_paths", None
        )
        resolution_changed = getattr(
            self.components_page, "component_resolution_changed", None
        )
        if callable(refresh_component_paths) and resolution_changed is not None:
            resolution_changed.connect(
                refresh_component_paths
            )
        whisper_page = getattr(main_window, "whisper_transcribe_page", None)
        refresh_whisper_paths = getattr(
            whisper_page, "refresh_component_paths", None
        )
        if callable(refresh_whisper_paths) and resolution_changed is not None:
            resolution_changed.connect(
                refresh_whisper_paths
            )
        return self.components_page

    # -------------------------------------------------------------- 外观

    def _build_appearance_tab(self, main_window, key: str) -> QWidget:
        recipes = SettingCardGroup("外观方案")
        main_window.appearance_preset_combo = ComboBox()
        main_window.appearance_preset_combo.setAccessibleName("外观方案")
        for title, key in (("专注阅读", "focus"), *((p.title, p.key) for p in APPEARANCE_PRESETS), ("自定义", "custom")):
            main_window.appearance_preset_combo.addItem(title, userData=key)
        main_window.appearance_preset_card = setting_card(
            FluentIcon.BRIGHTNESS, "外观方案", "纯色背景，适合长时间翻译与校对。",
            main_window.appearance_preset_combo, width=170,
        )
        main_window.appearance_preset_card.contentLabel.setWordWrap(True)
        recipes.addSettingCard(main_window.appearance_preset_card)
        main_window.appearance_preset_combo.currentIndexChanged.connect(main_window._on_appearance_preset_changed)
        main_window.appearance_image_button = PushButton("选择图片…")
        main_window.appearance_image_button.clicked.connect(main_window._on_appearance_image_select)
        main_window.appearance_status_card = setting_card(
            FluentIcon.PHOTO, "当前背景", "使用纯色背景。",
            main_window.appearance_image_button, width=130,
        )
        main_window.appearance_status_card.contentLabel.setWordWrap(True)
        recipes.addSettingCard(main_window.appearance_status_card)

        theme = SettingCardGroup("主题")

        main_window.theme_combo = ComboBox()
        main_window.theme_combo.addItem("浅色", userData="light")
        main_window.theme_combo.addItem("深色", userData="dark")
        main_window.theme_combo.addItem("跟随系统", userData="auto")
        theme.addSettingCard(
            setting_card(
                FluentIcon.BRIGHTNESS,
                "界面主题",
                "",
                main_window.theme_combo,
                width=170,
            )
        )

        main_window.accent_preset_combo = ComboBox()
        main_window.accent_preset_combo.addItem("自定义", userData=None)
        for preset in ACCENT_PRESETS:
            main_window.accent_preset_combo.addItem(preset.name, userData=preset)
        main_window.accent_preset_combo.setAccessibleName("配色预设")
        theme.addSettingCard(setting_card(
            FluentIcon.BRIGHTNESS, "配色预设",
            "",
            main_window.accent_preset_combo, width=220,
        ))
        main_window.accent_preset_combo.currentIndexChanged.connect(main_window._on_accent_preset_changed)

        main_window.accent_color_picker = AccentColorPicker()
        theme.addSettingCard(setting_card(
            FluentIcon.BRIGHTNESS, "强调色",
            "",
            main_window.accent_color_picker, width=340,
        ))
        main_window.accent_color_picker.color_changed.connect(main_window._on_accent_color_changed)

        main_window.font_bold_switch = SwitchButton()
        main_window.font_bold_switch.setAccessibleName("字体加粗")
        theme.addSettingCard(setting_card(
            FluentIcon.FONT, "字体加粗",
            "不影响导出的字幕",
            main_window.font_bold_switch, width=100,
        ))
        main_window.font_bold_switch.checkedChanged.connect(main_window._on_font_bold_changed)

        main_window.reduce_motion_switch = SwitchButton()
        main_window.reduce_motion_switch.setOnText("开启")
        main_window.reduce_motion_switch.setOffText("关闭")
        main_window.reduce_motion_switch.setAccessibleName("减少页面动态效果")
        theme.addSettingCard(setting_card(
            FluentIcon.LAYOUT, "减少页面动态效果", "任务进度仍保持可见",
            main_window.reduce_motion_switch, width=100,
        ))
        main_window.reduce_motion_switch.checkedChanged.connect(main_window._on_reduce_motion_changed)

        preview = SettingCardGroup("翻译预览表")

        main_window.preview_density_combo = ComboBox()
        for label, lines in PREVIEW_DENSITY:
            main_window.preview_density_combo.addItem(label, userData=lines)
        main_window.preview_density_combo.setCurrentIndex(1)
        preview.addSettingCard(
            setting_card(
                FluentIcon.LAYOUT,
                "预览行数",
                "双击字幕可查看全文",
                main_window.preview_density_combo,
                width=170,
            )
        )

        main_window.preview_font_spin = SpinBox()
        main_window.preview_font_spin.setRange(9, 24)
        main_window.preview_font_spin.setValue(13)
        main_window.preview_font_spin.setSuffix(" px")
        preview.addSettingCard(
            setting_card(
                FluentIcon.FONT_SIZE,
                "字号",
                "不影响导出的字幕",
                main_window.preview_font_spin,
                width=170,
            )
        )

        main_window.theme_combo.currentIndexChanged.connect(
            main_window._on_theme_combo_changed
        )
        main_window.preview_density_combo.currentIndexChanged.connect(
            main_window._on_preview_appearance_changed
        )
        main_window.preview_font_spin.valueChanged.connect(
            main_window._on_preview_appearance_changed
        )

        for group in (recipes, theme, preview):
            for card in group.findChildren(SettingCard):
                wrap_setting_card_text(card)
        content = self._stack_groups(recipes, theme, preview)

        tab_order = [
            main_window.appearance_preset_combo,
            main_window.appearance_image_button,
            main_window.theme_combo,
            main_window.accent_preset_combo,
            *main_window.accent_color_picker._buttons,
            main_window.accent_color_picker.custom_button,
            main_window.font_bold_switch.indicator,
            main_window.reduce_motion_switch.indicator,
            main_window.preview_density_combo,
            main_window.preview_font_spin,
        ]
        for previous, current in zip(tab_order, tab_order[1:]):
            QWidget.setTabOrder(previous, current)
        return content

    def _build_appearance_material_tab(self, main_window, key: str) -> QWidget:
        advanced = SettingCardGroup("背景与材质")
        main_window.appearance_background_group = advanced
        advanced.setAccessibleName("背景与材质")
        main_window.window_transparency_switch = SwitchButton()
        main_window.window_transparency_switch.setOnText("开启")
        main_window.window_transparency_switch.setOffText("关闭")
        main_window.window_transparency_switch.setAccessibleName("背景效果")
        main_window.window_transparency_switch.indicator.setAccessibleName("背景效果")
        main_window.window_transparency_card = setting_card(
            FluentIcon.BRIGHTNESS,
            "背景效果",
            WINDOW_TRANSPARENCY_CARD_HINT,
            main_window.window_transparency_switch,
            width=100,
        )
        advanced.addSettingCard(main_window.window_transparency_card)
        main_window._sync_window_transparency_status()
        main_window.window_transparency_switch.checkedChanged.connect(
            main_window._on_window_transparency_changed
        )

        opacity_controls = QWidget()
        opacity_layout = _responsive_control_flow(opacity_controls)
        main_window.window_background_opacity_combo = ComboBox()
        for label, value in (
            ("0%（无遮罩）", 0), ("25%", 25), ("50%（默认）", 50),
            ("70%", 70), ("85%", 85), ("100%（纯色）", 100),
            ("自定义", None),
        ):
            main_window.window_background_opacity_combo.addItem(label, userData=value)
        main_window.window_background_opacity_combo.setCurrentIndex(2)
        main_window.window_background_opacity_combo.setFixedWidth(170)
        main_window.window_background_opacity_combo.setAccessibleName("背景不透明度预设")
        main_window.window_background_opacity_spin = SpinBox()
        main_window.window_background_opacity_spin.setRange(0, 100)
        main_window.window_background_opacity_spin.setValue(50)
        main_window.window_background_opacity_spin.setSingleStep(1)
        main_window.window_background_opacity_spin.setKeyboardTracking(False)
        main_window.window_background_opacity_spin.setSuffix(" %")
        main_window.window_background_opacity_spin.setFixedWidth(140)
        main_window.window_background_opacity_spin.setAccessibleName("背景不透明度精细数值")
        opacity_layout.addWidget(main_window.window_background_opacity_combo)
        opacity_layout.addWidget(main_window.window_background_opacity_spin)
        advanced.addSettingCard(setting_card(
            FluentIcon.BRIGHTNESS, "背景不透明度",
            "数值越小背景越明显；输入后按回车生效",
            opacity_controls,
        ))
        main_window.window_background_opacity_combo.currentIndexChanged.connect(main_window._on_background_opacity_preset_changed)
        main_window.window_background_opacity_spin.valueChanged.connect(main_window._on_background_opacity_changed)

        surface_controls = QWidget()
        surface_layout = _responsive_control_flow(surface_controls)
        main_window.window_surface_opacity_combo = ComboBox()
        for label, value in (
            ("0%（全透明）", 0), ("25%", 25), ("50%", 50), ("70%（默认）", 70),
            ("85%", 85), ("90%", 90), ("100%（不透明）", 100), ("自定义", None),
        ):
            main_window.window_surface_opacity_combo.addItem(label, userData=value)
        main_window.window_surface_opacity_combo.setCurrentIndex(3)
        main_window.window_surface_opacity_combo.setFixedWidth(170)
        main_window.window_surface_opacity_combo.setAccessibleName("前景不透明度预设")
        main_window.window_surface_opacity_spin = SpinBox()
        main_window.window_surface_opacity_spin.setRange(0, 100)
        main_window.window_surface_opacity_spin.setValue(70)
        main_window.window_surface_opacity_spin.setSingleStep(1)
        main_window.window_surface_opacity_spin.setKeyboardTracking(False)
        main_window.window_surface_opacity_spin.setSuffix(" %")
        main_window.window_surface_opacity_spin.setFixedWidth(140)
        main_window.window_surface_opacity_spin.setAccessibleName("前景不透明度精细数值")
        surface_layout.addWidget(main_window.window_surface_opacity_combo)
        surface_layout.addWidget(main_window.window_surface_opacity_spin)
        main_window.window_surface_opacity_card = setting_card(
            FluentIcon.BRIGHTNESS, "前景不透明度",
            "导航、内容卡片与表格的底色",
            surface_controls,
        )
        advanced.addSettingCard(main_window.window_surface_opacity_card)
        main_window.window_surface_opacity_combo.currentIndexChanged.connect(main_window._on_surface_opacity_preset_changed)
        main_window.window_surface_opacity_spin.valueChanged.connect(main_window._on_surface_opacity_changed)

        controls = QWidget()
        layout = _responsive_control_flow(controls)
        combo = main_window.window_control_opacity_combo = ComboBox()
        for label, value in (
            ("0%（全透明）", 0), ("25%", 25), ("50%", 50), ("70%（默认）", 70),
            ("85%", 85), ("100%（不透明）", 100), ("自定义", None),
        ):
            combo.addItem(label, userData=value)
        combo.setCurrentIndex(3)
        combo.setFixedWidth(170)
        combo.setAccessibleName("控件与标签栏不透明度预设")
        spin = main_window.window_control_opacity_spin = SpinBox()
        spin.setRange(0, 100)
        spin.setValue(70)
        spin.setSingleStep(1)
        spin.setKeyboardTracking(False)
        spin.setSuffix(" %")
        spin.setFixedWidth(140)
        spin.setAccessibleName("控件与标签栏不透明度精细数值")
        layout.addWidget(combo)
        layout.addWidget(spin)
        card = setting_card(
            FluentIcon.BRIGHTNESS, "控件与标签栏不透明度",
            "输入框、按钮、页面标题与标签，以及导航和列表选中项的底色", controls,
        )
        main_window.window_control_opacity_card = card
        advanced.addSettingCard(card)
        combo.currentIndexChanged.connect(main_window._on_control_opacity_preset_changed)
        spin.valueChanged.connect(main_window._on_control_opacity_changed)

        popup_controls = QWidget()
        popup_layout = _responsive_control_flow(popup_controls)
        for attr, label, maximum, default, suffix in (
            ("window_popup_blur_spin", "模糊", 64, 24, " px"),
            ("window_popup_opacity_spin", "底色", 100, 85, " %"),
        ):
            spin = SpinBox()
            spin.setRange(0, maximum)
            spin.setValue(default)
            spin.setSuffix(suffix)
            spin.setKeyboardTracking(False)
            spin.setFixedWidth(140)
            spin.setAccessibleName("弹出菜单毛玻璃" + label)
            if attr == "window_popup_blur_spin":
                spin.setSpecialValueText("关闭")
                spin.setToolTip("柔化下拉菜单后方的内容，防止透字；默认 24 px")
            else:
                spin.setToolTip("下拉菜单底色的不透明度；默认 85%")
            setattr(main_window, attr, spin)
            field = QWidget(popup_controls)
            field_layout = QHBoxLayout(field)
            field_layout.setContentsMargins(0, 0, 0, 0)
            field_layout.setSpacing(6)
            field_layout.addWidget(QLabel(label, field))
            field_layout.addWidget(spin)
            popup_layout.addWidget(field)
            spin.valueChanged.connect(main_window._on_popup_frost_changed)
        advanced.addSettingCard(setting_card(
            FluentIcon.PHOTO, "弹出菜单毛玻璃",
            "0 px 为关闭",
            popup_controls,
        ))

        main_window.window_background_blur_spin = SpinBox()
        main_window.window_background_blur_spin.setRange(0, 64)
        main_window.window_background_blur_spin.setValue(24)
        main_window.window_background_blur_spin.setSpecialValueText("关闭")
        main_window.window_background_blur_spin.setSuffix(" px")
        main_window.window_background_blur_spin.setKeyboardTracking(False)
        main_window.window_background_blur_spin.setAccessibleName("图片毛玻璃模糊半径")
        main_window.window_background_blur_spin.setToolTip("柔化背景细节以便阅读；默认 24 px")
        advanced.addSettingCard(setting_card(
            FluentIcon.PHOTO, "图片毛玻璃",
            "仅作用于背景图片；0 为关闭",
            main_window.window_background_blur_spin, width=130,
        ))
        main_window.window_background_blur_spin.valueChanged.connect(main_window._on_background_blur_changed)

        image_controls = QWidget()
        image_layout = QVBoxLayout(image_controls)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_controls.setMinimumWidth(0)
        image_controls.setMaximumWidth(480)
        image_policy = image_controls.sizePolicy()
        image_policy.setHorizontalPolicy(QSizePolicy.Expanding)
        image_policy.setVerticalPolicy(QSizePolicy.Preferred)
        image_policy.setHeightForWidth(True)
        image_controls.setSizePolicy(image_policy)
        main_window.window_background_image_edit = LineEdit()
        main_window.window_background_image_edit.setReadOnly(True)
        main_window.window_background_image_edit.setPlaceholderText("未选择图片（只保存原文件绝对路径）")
        main_window.window_background_image_edit.setMinimumWidth(0)
        image_layout.addWidget(main_window.window_background_image_edit)
        buttons = QWidget(image_controls)
        buttons_layout = _responsive_control_flow(buttons)
        for attr, title, slot, icon in (
            ("window_background_select_button", "选择图片…", main_window._on_background_image_select, LineIcon.FOLDER),
            ("window_background_reload_button", "重新读取", main_window._on_background_image_reload, LineIcon.RELOAD),
            ("window_background_clear_button", "清除", main_window._on_background_image_clear, LineIcon.CLOSE),
        ):
            button = PushButton(title)
            button.setIcon(icon)
            setattr(main_window, attr, button)
            button.clicked.connect(slot)
            buttons_layout.addWidget(button)
        image_layout.addWidget(buttons)
        main_window.window_background_image_card = setting_card(
            FluentIcon.PHOTO, "窗口背景图片", WINDOW_BACKGROUND_IMAGE_CARD_HINT,
            image_controls,
        )
        main_window.window_background_image_card.contentLabel.setWordWrap(True)
        advanced.addSettingCard(main_window.window_background_image_card)
        main_window._sync_window_transparency_status()

        for card in advanced.findChildren(SettingCard):
            wrap_setting_card_text(card)
        content = self._stack_groups(advanced)
        tab_order = [
            main_window.window_transparency_switch.indicator,
            main_window.window_background_opacity_combo,
            main_window.window_background_opacity_spin,
            main_window.window_surface_opacity_combo,
            main_window.window_surface_opacity_spin,
            main_window.window_control_opacity_combo,
            main_window.window_control_opacity_spin,
            main_window.window_popup_blur_spin,
            main_window.window_popup_opacity_spin,
            main_window.window_background_blur_spin,
            main_window.window_background_image_edit,
            main_window.window_background_select_button,
            main_window.window_background_reload_button,
            main_window.window_background_clear_button,
        ]
        for previous, current in zip(tab_order, tab_order[1:]):
            QWidget.setTabOrder(previous, current)
        return content
