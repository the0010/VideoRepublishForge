from __future__ import annotations

from pathlib import PurePath

from PyQt5.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QUrl,
    pyqtSignal,
)
from PyQt5.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QKeySequence,
    QPainter,
    QPen,
)
from PyQt5.QtWidgets import (
    QAction,
    QActionGroup,
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QShortcut,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    Flyout,
    PrimaryPushButton,
    PushButton,
    TransparentPushButton,
)

from gui.animated_visibility import set_animated_visible
from gui.components.responsive_widgets import ElidingLabel
from gui.components.translation_document_list import TranslationDocumentList
from gui.components.workspace_shell import (
    Divider,
    PaneDrawer,
    PillButton,
    StatusProgressBar,
    WorkspaceSurface,
)
from gui.fluent_theme import apply_page_title_style, apply_primary_button_style
from gui.theme_surfaces import apply_control_opacity
from gui.design_tokens import (
    COMPACT_CONTENT_WIDTH,
    DOCUMENT_TITLE_PIXEL_SIZE,
    LOG_DRAWER_MAX_HEIGHT,
    PANE_DEFAULT_WIDTH,
    PANE_MAX_WIDTH,
    PANE_MIN_WIDTH,
    TOOLBAR_SPACING,
    swiss_colors,
)
from gui.line_icons import LineIcon
from gui.preview_appearance_flyout import PreviewAppearanceView
from gui.subtitle_table import SubtitlePreviewTable, SubtitleTableModel
from gui.translation_workspace_model import (
    COMMAND_EXPORT,
    COMMAND_PAUSE,
    NOTICE_ERROR,
    NOTICE_WARNING,
    SCOPE_ALL_PENDING,
    SCOPE_CURRENT,
    PageNotice,
    TranslationPageState,
)


class TranslationWorkspacePage(QWidget):
    """统一翻译工作台：页面自持控件，只通过 ``render(state)`` 与意图信号对外。

    布局是资源管理器式的三区：左侧文件窗格、右侧字幕内容、底部状态栏，共用
    一层前景表面（``WorkspaceSurface``），区与区之间只靠 1 px 分隔线。
    工作区窄于 ``COMPACT_CONTENT_WIDTH`` 时左窗格收进覆盖抽屉，由命令条左侧的
    “文件（N）”按钮打开。
    """

    _DRAWER_DURATION_MS = 160

    filesDropped = pyqtSignal(tuple)
    importFilesRequested = pyqtSignal()
    importFolderRequested = pyqtSignal()
    documentActivated = pyqtSignal(str)
    startRequested = pyqtSignal()
    pauseRequested = pyqtSignal()
    exportRequested = pyqtSignal(str)
    retranslateCurrentRequested = pyqtSignal()
    retranslateAllRequested = pyqtSignal()
    retranslateSelectedRequested = pyqtSignal()
    prioritizeRequested = pyqtSignal()
    rowsRetranslateRequested = pyqtSignal(list)
    rowsDeleteRequested = pyqtSignal(list)
    rowsMergeRequested = pyqtSignal(list)
    translationEdited = pyqtSignal(int)
    rowSelectionChanged = pyqtSignal()
    scopeChanged = pyqtSignal(str)
    tasksContinueRequested = pyqtSignal(tuple)
    tasksPauseRequested = pyqtSignal(tuple)
    tasksForgetRequested = pyqtSignal(tuple, bool)
    tasksRestoreRequested = pyqtSignal(tuple)
    tasksExportRequested = pyqtSignal(tuple)
    cleanupCompletedRequested = pyqtSignal()
    retainedCatalogRequested = pyqtSignal()
    videoCandidateChosen = pyqtSignal(str)
    videoRelinkRequested = pyqtSignal()
    previewAppearanceChanged = pyqtSignal(int, int)

    EXPORT_ORIGINAL = "original"
    EXPORT_TRANSLATED = "translated"
    EXPORT_ALL = "all"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("translationWorkspaceInterface")
        self.setAcceptDrops(True)
        self._state = TranslationPageState()
        self._rendered_catalog = None
        self._rendered_video = None
        self.video_candidate_actions: tuple[QAction, ...] = ()
        self._animation_enabled = True
        self._file_pane_collapsed = False
        self._file_drawer_open = False
        self._pane_width = PANE_DEFAULT_WIDTH
        # Replaceable in tests so they never open a real Explorer window.
        self._open_url = QDesktopServices.openUrl

    def build(self) -> None:
        """构建工作台页。

        API、翻译设置与输出选项在各自页面维护。
        """
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 12, 24, 12)
        outer.setSpacing(10)

        # 命令与动作先建：内容区的“重译选中”按钮跟随状态栏菜单里的同名动作。
        self._build_commands()
        self._build_status_segments()
        outer.addWidget(self._build_page_heading())

        surface = WorkspaceSurface()
        surface.setObjectName("translationWorkspaceSurface")
        surface_layout = QVBoxLayout(surface)
        # Keep children inside the painted 1 px outline.
        surface_layout.setContentsMargins(1, 1, 1, 1)
        surface_layout.setSpacing(0)
        self.workspace_surface = surface

        self.file_pane = self._build_file_pane()
        self.content_pane = self._build_content_pane()
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("translationPaneSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(5)
        splitter.addWidget(self.file_pane)
        splitter.addWidget(self.content_pane)
        # 拖动只改左窗格宽度；窗口缩放把增减的宽度全部交给字幕内容。
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([PANE_DEFAULT_WIDTH, PANE_DEFAULT_WIDTH * 3])
        splitter.splitterMoved.connect(self._remember_pane_width)
        self.pane_splitter = splitter
        self.workspace_splitter = splitter
        surface.set_file_pane(self.file_pane)
        # 没有任何字幕时，两栏合并成一个居中的拖放区。
        self.body_stack = QStackedWidget()
        self.body_stack.setObjectName("translationWorkspaceBody")
        self.body_stack.addWidget(self._build_empty_state())
        self.body_stack.addWidget(splitter)
        self.body_stack.setCurrentWidget(self.empty_drop_zone)
        surface_layout.addWidget(self.body_stack, 1)
        surface_layout.addWidget(self._build_log_drawer())
        surface_layout.addWidget(self._build_status_bar())
        outer.addWidget(surface, 1)
        self._build_file_drawer(surface)
        surface.installEventFilter(self)
        self._build_shortcuts()
        self._set_tab_order()

    def _build_page_heading(self) -> QWidget:
        heading = QWidget()
        layout = QHBoxLayout(heading)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        title = QLabel("字幕翻译")
        title.setObjectName("translationWorkspaceTitle")
        apply_page_title_style(title)
        layout.addWidget(title, 0, Qt.AlignLeft | Qt.AlignVCenter)
        layout.addStretch(1)

        self.btn_import_subtitles = PushButton("导入字幕")
        import_menu = QMenu(self.btn_import_subtitles)
        import_files = import_menu.addAction("选择字幕文件…")
        import_folder = import_menu.addAction("选择字幕文件夹…")
        import_files.triggered.connect(lambda *_: self.importFilesRequested.emit())
        import_folder.triggered.connect(lambda *_: self.importFolderRequested.emit())
        self.btn_import_subtitles.setMenu(import_menu)
        self.import_subtitles_menu = import_menu
        layout.addWidget(self.btn_import_subtitles, 0, Qt.AlignRight | Qt.AlignVCenter)
        return heading

    # ------------------------------------------------------------------
    # 左侧文件窗格

    def _build_file_pane(self) -> QWidget:
        pane = QWidget()
        pane.setObjectName("translationFilePane")
        pane.setMinimumWidth(PANE_MIN_WIDTH)
        pane.setMaximumWidth(PANE_MAX_WIDTH)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        documents = TranslationDocumentList(pane)
        self.translation_document_list = documents
        documents.documentSelected.connect(self.documentActivated)
        documents.continueRequested.connect(self.tasksContinueRequested)
        documents.pauseSelectedRequested.connect(self.tasksPauseRequested)
        documents.pauseAllRequested.connect(self.pauseRequested)
        documents.forgetRequested.connect(self.tasksForgetRequested)
        documents.restoreRequested.connect(self.tasksRestoreRequested)
        documents.exportRequested.connect(self.tasksExportRequested)
        documents.retainedCatalogRequested.connect(self.retainedCatalogRequested)
        layout.addWidget(documents)
        return pane

    def _build_empty_state(self) -> QWidget:
        zone = _EmptyDropZone()
        zone.setObjectName("translationEmptyState")
        zone.importFilesRequested.connect(self.importFilesRequested)
        zone.importFolderRequested.connect(self.importFolderRequested)
        self.empty_drop_zone = zone
        return zone

    def set_task_animation_enabled(self, enabled: bool) -> None:
        self._animation_enabled = bool(enabled)
        self.translation_document_list.set_animation_enabled(enabled)
        if not enabled and self._drawer_animation.state() == QPropertyAnimation.Running:
            self._drawer_animation.setCurrentTime(self._drawer_animation.totalDuration())

    # ------------------------------------------------------------------
    # 窄窗口：左窗格收进覆盖抽屉

    def _build_file_drawer(self, surface: QWidget) -> None:
        drawer = PaneDrawer(surface, accessible_name="字幕文件")
        drawer.setObjectName("translationFileDrawer")
        drawer.hide()
        self.file_drawer = drawer
        drawer.closeRequested.connect(self.close_file_drawer)
        self._drawer_animation = QPropertyAnimation(drawer, b"pos", self)
        self._drawer_animation.setDuration(self._DRAWER_DURATION_MS)
        self._drawer_animation.setEasingCurve(QEasingCurve.OutCubic)
        self._drawer_animation.finished.connect(self._drawer_animation_finished)
        # 在抽屉里打开字幕后自动收回；勾选不收回。
        self.translation_document_list.documentSelected.connect(
            lambda *_: self.close_file_drawer()
        )

    def is_file_pane_collapsed(self) -> bool:
        return self._file_pane_collapsed

    def is_file_drawer_open(self) -> bool:
        return self._file_drawer_open

    def _remember_pane_width(self, *_args) -> None:
        self._pane_width = self.pane_splitter.sizes()[0]

    def _update_pane_mode(self, surface_width: int) -> None:
        collapsed = surface_width < COMPACT_CONTENT_WIDTH
        if collapsed == self._file_pane_collapsed:
            if self._file_drawer_open:
                self.file_drawer.setGeometry(self._drawer_geometry())
            return
        pane = self.file_pane
        if collapsed:
            # 不在这里记宽度：窗口变窄时分割器可能已把左窗格挤到最小，
            # 只有用户拖动（splitterMoved）才改变要恢复的宽度。
            self._file_pane_collapsed = True
            self.workspace_surface.set_file_pane(None)
            self.file_drawer.set_pane(pane)
        else:
            focus_in_pane = pane.isAncestorOf(self.window().focusWidget())
            self.close_file_drawer(animated=False)
            self._file_pane_collapsed = False
            self.pane_splitter.insertWidget(0, pane)
            pane.show()
            # 先让表面按新宽度排好子控件，再把左窗格原来的宽度交还给它；
            # 左窗格不随窗口伸缩（stretch 0），之后缩放也保持这个宽度。
            self.workspace_surface.layout().activate()
            splitter = self.pane_splitter
            rest = splitter.width() - splitter.handleWidth() - self._pane_width
            splitter.setSizes([self._pane_width, max(1, rest)])
            self.workspace_surface.set_file_pane(pane)
            if focus_in_pane:
                self.translation_document_list.list_widget.setFocus(Qt.OtherFocusReason)
        self.btn_toggle_file_pane.setVisible(collapsed)
        self.preview_toolbar.refresh_layout()

    def _drawer_geometry(self) -> QRect:
        body = self.body_stack.geometry()
        width = max(PANE_MIN_WIDTH, min(PANE_DEFAULT_WIDTH, body.width() - 48))
        return QRect(body.x(), body.y(), width, body.height())

    def toggle_file_drawer(self) -> None:
        if self._file_drawer_open:
            self.close_file_drawer()
        else:
            self.open_file_drawer()

    def open_file_drawer(self) -> None:
        if not self._file_pane_collapsed or self._file_drawer_open:
            return
        self._file_drawer_open = True
        drawer = self.file_drawer
        end = self._drawer_geometry()
        drawer.setGeometry(end)
        drawer.show()
        drawer.raise_()
        self._slide_drawer(QPoint(end.x() - end.width(), end.y()), end.topLeft())
        self.content_pane.installEventFilter(self)
        self.translation_document_list.list_widget.setFocus(Qt.OtherFocusReason)

    def close_file_drawer(self, *, animated: bool = True) -> None:
        if not self._file_drawer_open:
            return
        self._file_drawer_open = False
        self.content_pane.removeEventFilter(self)
        drawer = self.file_drawer
        # 焦点在抽屉内时，先交还给切换按钮再收起。
        if drawer.isAncestorOf(self.window().focusWidget()):
            self.btn_toggle_file_pane.setFocus(Qt.OtherFocusReason)
        start = drawer.pos()
        end = QPoint(self.body_stack.x() - drawer.width(), start.y())
        if animated:
            self._slide_drawer(start, end)
        else:
            self._drawer_animation.stop()
            drawer.hide()

    def _slide_drawer(self, start: QPoint, end: QPoint) -> None:
        animation = self._drawer_animation
        animation.stop()
        if not self._animation_enabled or not self.isVisible():
            self.file_drawer.move(end)
            self._drawer_animation_finished()
            return
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.start()

    def _drawer_animation_finished(self) -> None:
        if not self._file_drawer_open:
            self.file_drawer.hide()

    def eventFilter(self, watched, event):
        if watched is self.workspace_surface and event.type() == QEvent.Resize:
            self._update_pane_mode(event.size().width())
        elif (watched is self.content_pane and event.type() == QEvent.MouseButtonPress
              and self._file_drawer_open):
            self.close_file_drawer()
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # 键盘：F6 在窗格间切换，Ctrl+O 导入，Ctrl+F 搜索字幕

    def _build_shortcuts(self) -> None:
        bindings = (
            (QKeySequence(Qt.Key_F6), lambda: self.cycle_focus(1)),
            (QKeySequence(Qt.SHIFT + Qt.Key_F6), lambda: self.cycle_focus(-1)),
            (QKeySequence.Open, lambda: self.importFilesRequested.emit()),
            (QKeySequence.Find, self.focus_document_search),
        )
        self._shortcuts = []
        for sequence, handler in bindings:
            shortcut = QShortcut(sequence, self)
            # 只在本页显示时生效，避免与其他页面的窗口级快捷键冲突。
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.setEnabled(False)
            shortcut.activated.connect(handler)
            self._shortcuts.append(shortcut)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        for shortcut in getattr(self, "_shortcuts", ()):
            shortcut.setEnabled(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        for shortcut in getattr(self, "_shortcuts", ()):
            shortcut.setEnabled(False)
        if hasattr(self, "file_drawer"):
            self.close_file_drawer(animated=False)

    def _focus_regions(self) -> tuple[QWidget, ...]:
        if self._file_pane_collapsed and not self._file_drawer_open:
            files = self.btn_toggle_file_pane
        else:
            files = self.translation_document_list.list_widget
        if not files.isVisible():
            files = self.translation_document_list.search_edit
        return (files, self.preview_table, self.command_stack.currentWidget())

    def cycle_focus(self, step: int = 1) -> None:
        regions = [widget for widget in self._focus_regions()
                   if widget is not None and widget.isVisible() and widget.isEnabled()]
        if not regions:
            return
        focused = self.window().focusWidget()
        current = next((index for index, widget in enumerate(regions)
                        if widget is focused or widget.isAncestorOf(focused)), None)
        if current is None and self.file_drawer.isAncestorOf(focused):
            current = 0
        target = regions[0 if current is None else (current + step) % len(regions)]
        if target is not self.translation_document_list.list_widget:
            self.close_file_drawer()
        target.setFocus(Qt.TabFocusReason if step > 0 else Qt.BacktabFocusReason)

    def focus_document_search(self) -> None:
        if self.body_stack.currentWidget() is not self.pane_splitter:
            return
        self.open_file_drawer()
        search = self.translation_document_list.search_edit
        search.setFocus(Qt.ShortcutFocusReason)
        search.selectAll()

    def _set_tab_order(self) -> None:
        documents = self.translation_document_list
        chain = (
            self.btn_import_subtitles, documents.search_edit, documents.btn_filter,
            documents.list_widget, self.btn_toggle_file_pane, self.translation_video_button,
            self.btn_retranslate_selected, self.btn_delete_selected,
            self.btn_preview_appearance, self.btn_export_menu, self.preview_table,
            self.log_toggle_btn, self.translation_scope_combo,
            self.btn_more_translation_actions, self.btn_translate, self.btn_pause_run,
            self.export_command,
        )
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    # ------------------------------------------------------------------
    # 右侧内容区：命令条 + 字幕表

    def _build_content_pane(self) -> QWidget:
        pane = QWidget()
        pane.setObjectName("translationContentPane")
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_command_bar())
        layout.addWidget(self._build_notice_bar())
        layout.addWidget(Divider())
        layout.addWidget(self._build_preview_section(), 1)

        self._content_placeholder = QLabel("从左侧选择字幕，在这里校对译文")
        self._content_placeholder.setObjectName("translationContentPlaceholder")
        self._content_placeholder.setProperty("muted", True)
        self._content_placeholder.setAlignment(Qt.AlignCenter)
        self._content_placeholder.setWordWrap(True)
        layout.addWidget(self._content_placeholder, 1)
        return pane

    def _build_document_header(self) -> QWidget:
        header = QWidget()
        layout = QHBoxLayout(header)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(TOOLBAR_SPACING)

        # 窄窗口时左窗格收起，这个按钮打开文件抽屉。
        self.btn_toggle_file_pane = PushButton("文件（0）")
        self.btn_toggle_file_pane.setObjectName("translationFilePaneToggle")
        self.btn_toggle_file_pane.setToolTip("显示字幕文件列表（Ctrl+F 搜索）")
        self.btn_toggle_file_pane.clicked.connect(lambda *_: self.toggle_file_drawer())
        self.btn_toggle_file_pane.hide()
        layout.addWidget(self.btn_toggle_file_pane, 0, Qt.AlignVCenter)

        # 只显示文件名；完整路径在工具提示和右键菜单里。
        title = ElidingLabel("")
        title.setObjectName("translationDocumentTitle")
        title.setAccessibleName("当前字幕")
        font = QFont(title.font())
        font.setPixelSize(DOCUMENT_TITLE_PIXEL_SIZE)
        font.setWeight(QFont.DemiBold)
        title.setFont(font)
        title.setContextMenuPolicy(Qt.CustomContextMenu)
        title.customContextMenuRequested.connect(
            lambda pos: self.document_path_menu.popup(title.mapToGlobal(pos))
        )
        self.translation_document_title_label = title
        layout.addWidget(title, 1)

        path_menu = QMenu(title)
        self.action_copy_document_path = path_menu.addAction("复制路径")
        self.action_open_document_folder = path_menu.addAction("打开所在文件夹")
        self.action_copy_document_path.triggered.connect(self._copy_document_path)
        self.action_open_document_folder.triggered.connect(self._open_document_folder)
        self.action_copy_document_path.setEnabled(False)
        self.action_open_document_folder.setEnabled(False)
        self.document_path_menu = path_menu

        # 视频关联是一个胶囊按钮：状态写在按钮上，候选、路径和重新查找在菜单里。
        self.translation_video_button = PillButton("未关联视频")
        self.translation_video_button.setObjectName("translationVideoLink")
        self.translation_video_button.setAccessibleName("对应视频")
        self.translation_video_button.hide()
        self.video_menu = QMenu(self.translation_video_button)
        self.video_menu.setToolTipsVisible(True)
        self.translation_video_button.clicked.connect(self._show_video_menu)
        self.action_relink_video = QAction("重新查找视频", self)
        self.action_relink_video.setToolTip("重新在当前字幕所在目录查找对应视频")
        self.action_relink_video.triggered.connect(lambda *_: self.videoRelinkRequested.emit())
        layout.addWidget(self.translation_video_button, 0, Qt.AlignVCenter)
        return header

    def _show_video_menu(self) -> None:
        button = self.translation_video_button
        self.video_menu.popup(button.mapToGlobal(QPoint(0, button.height() + 2)))

    def _copy_document_path(self) -> None:
        path = self._state.document_path
        if path:
            QApplication.clipboard().setText(path)

    def _open_document_folder(self) -> None:
        path = self._state.document_path
        if path:
            self._open_url(QUrl.fromLocalFile(str(PurePath(path).parent)))

    def _build_notice_bar(self) -> QWidget:
        self.notice_bar = _NoticeBar()
        self.notice_bar.setObjectName("translationNoticeBar")
        self.notice_bar.hide()
        return self.notice_bar

    def _build_command_bar(self) -> QWidget:
        self.translation_document_metadata_summary = self._build_document_header()
        self.translation_document_metadata_summary.setObjectName(
            "translationDocumentMetadataSummary"
        )
        self.translation_document_metadata_summary.setVisible(False)

        selection_group = QWidget()
        selection_layout = QHBoxLayout(selection_group)
        selection_layout.setContentsMargins(0, 0, 0, 0)
        selection_layout.setSpacing(TOOLBAR_SPACING)
        self.preview_selection_label = QLabel("未选择字幕")
        self.preview_selection_label.setProperty("muted", True)
        selection_layout.addWidget(self.preview_selection_label)

        self.btn_retranslate_selected = PushButton("重译选中")
        self.btn_retranslate_selected.setEnabled(
            self.action_retranslate_selected.isEnabled()
        )
        self.btn_retranslate_selected.clicked.connect(
            self.action_retranslate_selected.trigger
        )
        self.action_retranslate_selected.changed.connect(
            lambda: self.btn_retranslate_selected.setEnabled(
                self.action_retranslate_selected.isEnabled()
            )
        )
        self.btn_retranslate_selected.setToolTip("请先在表格中选择要重译的字幕行")
        selection_layout.addWidget(self.btn_retranslate_selected)

        self.btn_delete_selected = PushButton("删除选中")
        self.btn_delete_selected.setToolTip("删除所选字幕行；不会删除字幕源文件")
        self.btn_delete_selected.clicked.connect(
            lambda: self.rowsDeleteRequested.emit(self.preview_table.selected_rows())
        )
        self.btn_delete_selected.hide()
        selection_layout.addWidget(self.btn_delete_selected)

        view_group = QWidget()
        view_layout = QHBoxLayout(view_group)
        view_layout.setContentsMargins(0, 0, 0, 0)
        view_layout.setSpacing(TOOLBAR_SPACING)
        # 行高/字号就地可调：这两个参数只有对着表格看才知道调对没有。
        self.preview_appearance_flyout = PreviewAppearanceView()
        self.preview_appearance_flyout.changed.connect(self.previewAppearanceChanged)
        self.btn_preview_appearance = TransparentPushButton("显示")
        self.btn_preview_appearance.setToolTip("调整预览表的行高与字号")
        self.btn_preview_appearance.clicked.connect(
            lambda: Flyout.make(
                self.preview_appearance_flyout,
                self.btn_preview_appearance,
                self.window(),
                isDeleteOnClose=False,
            )
        )
        view_layout.addWidget(self.btn_preview_appearance)
        view_layout.addWidget(self.btn_export_menu)

        self.preview_toolbar = _CommandBar(
            self.translation_document_metadata_summary, selection_group, view_group
        )
        self.preview_toolbar.setObjectName("translationCommandBar")
        return self.preview_toolbar

    def _build_preview_section(self) -> QWidget:
        self.preview_group = QWidget()
        self.preview_group.setObjectName("translationPreviewArea")
        self.preview_group.setVisible(False)
        self.preview_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        preview_layout = QVBoxLayout(self.preview_group)
        preview_layout.setContentsMargins(12, 4, 12, 4)
        preview_layout.setSpacing(0)

        self.preview_table = SubtitlePreviewTable()
        # 表格自身滚动；最小高度保留表头加一整行。
        self.preview_table.setMinimumHeight(72)
        self.preview_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self.preview_model = SubtitleTableModel(self.preview_table)
        self.preview_table.setModel(self.preview_model)

        # sectionResized 不再接任何东西：行高是常量，列宽变化不产生工作，
        # 「行高 → 滚动条 → Stretch 列宽 → 行高」那条环就此断开。
        self.preview_model.translationEdited.connect(self.translationEdited)
        self.preview_table.selectionModel().selectionChanged.connect(
            lambda *_: self.rowSelectionChanged.emit()
        )
        self.preview_table.mergeRequested.connect(self.rowsMergeRequested)
        self.preview_table.deleteRequested.connect(self.rowsDeleteRequested)
        self.preview_table.retranslateRequested.connect(self.rowsRetranslateRequested)

        preview_layout.addWidget(self.preview_table, 1)
        return self.preview_group

    # ------------------------------------------------------------------
    # 底部状态栏与日志抽屉

    def _build_commands(self) -> None:
        self.translation_scope_combo = ComboBox()
        self.translation_scope_combo.setObjectName("translationScopeSelector")
        self.translation_scope_combo.addItem("当前字幕", userData=SCOPE_CURRENT)
        self.translation_scope_combo.addItem("全部待译字幕", userData=SCOPE_ALL_PENDING)
        self.translation_scope_combo.setCurrentIndex(0)
        self.translation_scope_combo.setEnabled(False)
        self.translation_scope_combo.setAccessibleName("翻译范围")
        self.translation_scope_combo.currentIndexChanged.connect(
            lambda *_: self.scopeChanged.emit(self.scope())
        )

        self.btn_translate = PrimaryPushButton("开始翻译")
        apply_primary_button_style(self.btn_translate)
        self.btn_start = self.btn_translate
        self.btn_translate.setEnabled(False)
        self.btn_translate.clicked.connect(lambda *_: self.startRequested.emit())

        self.btn_pause_run = PushButton("暂停本次")
        self.btn_stop = self.btn_pause_run
        self.btn_pause_run.setEnabled(False)
        self.btn_pause_run.clicked.connect(lambda *_: self.pauseRequested.emit())

        self.btn_export_menu = PushButton("导出")
        export_menu = QMenu(self.btn_export_menu)
        self.action_export_original = export_menu.addAction("当前原文 SRT…")
        self.action_export_translated = export_menu.addAction("当前译文 SRT…")
        export_menu.addSeparator()
        self.action_export_all_translated = export_menu.addAction("全部已译文件…")
        self.action_export_original.setEnabled(False)
        self.action_export_translated.setEnabled(False)
        self.action_export_all_translated.setEnabled(False)
        for action, scope in (
            (self.action_export_original, self.EXPORT_ORIGINAL),
            (self.action_export_translated, self.EXPORT_TRANSLATED),
            (self.action_export_all_translated, self.EXPORT_ALL),
        ):
            action.triggered.connect(lambda *_, value=scope: self.exportRequested.emit(value))
        self.btn_export_menu.setMenu(export_menu)
        self.export_translation_menu = export_menu

        self.btn_more_translation_actions = PushButton("任务操作")
        more_menu = QMenu(self.btn_more_translation_actions)
        self.action_retranslate_current_full = more_menu.addAction("重新翻译当前整篇…")
        self.action_retranslate_all_full = more_menu.addAction("重新翻译全部…")
        # This shared action backs the visible table command; it does not also
        # belong in the menu for whole-file operations.
        self.action_retranslate_selected = QAction("重新翻译选中字幕", self)
        more_menu.addSeparator()
        self.action_prioritize_current = more_menu.addAction("优先翻译当前文件")
        more_menu.addSeparator()
        self.action_cleanup_completed = more_menu.addAction("清理已完成")
        self.action_cleanup_completed.setToolTip("移除已完成任务的记录，保留源文件、译文和断点")
        self.action_cleanup_completed.setEnabled(False)
        self.action_cleanup_completed.triggered.connect(
            lambda *_: self.cleanupCompletedRequested.emit()
        )
        self.action_retranslate_current_full.setEnabled(False)
        self.action_retranslate_all_full.setEnabled(False)
        self.action_retranslate_selected.setEnabled(False)
        self.action_prioritize_current.setEnabled(False)
        self.action_retranslate_current_full.triggered.connect(
            lambda *_: self.retranslateCurrentRequested.emit()
        )
        self.action_retranslate_all_full.triggered.connect(
            lambda *_: self.retranslateAllRequested.emit()
        )
        self.action_retranslate_selected.triggered.connect(
            lambda *_: self.retranslateSelectedRequested.emit()
        )
        self.action_prioritize_current.triggered.connect(
            lambda *_: self.prioritizeRequested.emit()
        )
        self.btn_more_translation_actions.setMenu(more_menu)

        self.command_stack = QStackedWidget()
        self.command_stack.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.export_command = PrimaryPushButton("导出译文")
        apply_primary_button_style(self.export_command)
        self.export_command.clicked.connect(self._export_scope)
        for command in (self.btn_translate,
                        self.btn_pause_run, self.export_command):
            self.command_stack.addWidget(command)
        self.command_stack.setCurrentWidget(self.btn_translate)

    def _build_status_segments(self) -> None:
        # 原先分散在执行卡、预览底部与日志行的几段状态文字，现在只是状态栏
        # 摘要的组成部分；主窗口仍按原名称写入。
        self.progress_label = _StatusSegment("就绪", self)
        self.current_document_progress_label = _StatusSegment("当前：—", self)
        self.duplicate_skip_hint_label = _StatusSegment("", self, visible=False)
        self.preview_count_label = _StatusSegment("", self)
        self._status_segments = (
            self.progress_label,
            self.duplicate_skip_hint_label,
            self.current_document_progress_label,
            self.preview_count_label,
        )
        for segment in self._status_segments:
            segment.changed.connect(self._refresh_status_summary)

    def _build_status_bar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("translationStatusBar")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.progress_bar = StatusProgressBar()
        self.progress_bar.setAccessibleName("本次任务总体进度")
        layout.addWidget(self.progress_bar)

        summary_group = QWidget()
        summary_layout = QHBoxLayout(summary_group)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setSpacing(TOOLBAR_SPACING)
        self.status_summary_label = _WorkspaceProgressLabel("")
        self.status_summary_label.setObjectName("translationStatusSummary")
        self.status_summary_label.setAccessibleName("翻译状态")
        self.status_summary_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        summary_layout.addWidget(self.status_summary_label, 1)
        self.log_toggle_btn = TransparentPushButton("日志 ▸")
        self.log_toggle_btn.setCheckable(True)
        self.log_toggle_btn.setChecked(False)
        self.log_toggle_btn.setMinimumHeight(24)
        self.log_toggle_btn.clicked.connect(self.toggle_log)
        summary_layout.addWidget(self.log_toggle_btn)

        controls = QWidget()
        controls_layout = QHBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(TOOLBAR_SPACING)
        controls_layout.addWidget(QLabel("翻译范围"))
        controls_layout.addWidget(self.translation_scope_combo)
        controls_layout.addWidget(self.btn_more_translation_actions)
        controls_layout.addWidget(self.command_stack)

        row = _StatusRow(summary_group, controls)
        row.setObjectName("translationStatusRow")
        layout.addWidget(row)
        self.translation_status_bar = bar
        self._refresh_status_summary()
        return bar

    def _build_log_drawer(self) -> QWidget:
        drawer = QWidget()
        drawer.setObjectName("translationLogDrawer")
        layout = QVBoxLayout(drawer)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(Divider())
        # QPlainTextEdit, not QTextEdit: with ``maximumBlockCount`` set, every
        # append past the cap drops the first block, and QTextEdit's rich-text
        # layout re-lays out the whole document each time -- measured at ~20-50 ms
        # per line once full, on the GUI thread, so opening the panel during a
        # run made the window stutter and go "not responding".  QPlainTextEdit's
        # layout handles the same append in ~0.3 ms and still renders the ANSI
        # character formats that ``append_ansi_lines`` applies.
        self.log_text = QPlainTextEdit()
        self.log_text.setObjectName("translationLog")
        self.log_text.setReadOnly(True)
        self.log_text.document().setMaximumBlockCount(5000)
        self.log_text.setFrameShape(QFrame.Shape.NoFrame)
        log_margin = QWidget()
        margin_layout = QVBoxLayout(log_margin)
        margin_layout.setContentsMargins(12, 6, 12, 6)
        margin_layout.addWidget(self.log_text)
        layout.addWidget(log_margin)
        drawer.setMaximumHeight(LOG_DRAWER_MAX_HEIGHT)
        drawer.setVisible(False)
        self.log_drawer = drawer
        return drawer

    def _refresh_status_summary(self) -> None:
        label = getattr(self, "status_summary_label", None)
        if label is None:
            return
        parts = [
            segment.text()
            for segment in self._status_segments
            if segment.isVisible() and segment.text()
            and not (segment is self.current_document_progress_label
                     and segment.text() == "当前：—")
        ]
        label.setText(" · ".join(parts))
        label.setToolTip("\n".join(parts))

    # ------------------------------------------------------------------
    # 页面状态

    def scope(self) -> str:
        return str(self.translation_scope_combo.currentData() or SCOPE_CURRENT)

    def current_document_id(self) -> str | None:
        return self.translation_document_list.current_document_id

    def render_state(self, state: TranslationPageState) -> None:
        """把一份页面状态完整地画到控件上；不读写主窗口。"""
        self._state = state
        self._render_catalog(state)
        self._render_commands(state)
        self._render_document_header(state)
        self._render_video(state)
        self.notice_bar.set_notice(state.notice)

    def _render_catalog(self, state: TranslationPageState) -> None:
        documents = self.translation_document_list
        catalog = (state.documents, state.hidden_documents, state.active_document_id,
                   state.document_loading)
        if (catalog != self._rendered_catalog
                or documents.current_document_id != state.active_document_id):
            self._rendered_catalog = catalog
            documents.set_documents(state.documents, state.hidden_documents,
                                    state.active_document_id)
            documents.set_active_document_id(state.active_document_id, emit=False)
        documents.setEnabled(True)
        self.btn_toggle_file_pane.setText(f"文件（{len(state.documents)}）")
        self.translation_scope_combo.setEnabled(state.scope_enabled)
        self.action_cleanup_completed.setEnabled(state.cleanup_enabled)
        body = (self.empty_drop_zone if state.empty and not state.hidden_documents
                else self.pane_splitter)
        if self.body_stack.currentWidget() is not body:
            if body is self.empty_drop_zone:
                self.close_file_drawer(animated=False)
            self.body_stack.setCurrentWidget(body)

    def _render_commands(self, state: TranslationPageState) -> None:
        actions = state.actions
        self.btn_translate.setText(actions.primary_label)
        self.btn_translate.setEnabled(actions.primary_enabled)
        self.btn_translate.setToolTip(actions.primary_tooltip)
        self.btn_pause_run.setText(actions.pause_label)
        self.btn_pause_run.setEnabled(actions.pause_enabled)
        self.action_export_original.setEnabled(actions.export_original_enabled)
        self.action_export_translated.setEnabled(actions.export_translated_enabled)
        self.action_export_all_translated.setEnabled(actions.export_all_enabled)
        self.action_retranslate_selected.setEnabled(state.retranslate_selected_enabled)
        self.action_retranslate_current_full.setEnabled(state.retranslate_current_enabled)
        self.action_retranslate_all_full.setEnabled(state.retranslate_all_enabled)
        self.action_prioritize_current.setEnabled(actions.prioritize_enabled)
        self.preview_table.set_actions_enabled(state.editable)
        self.preview_table.setEnabled(state.table_enabled)
        self.preview_model.set_editing_enabled(state.editable)
        self.translation_video_button.setEnabled(state.video_controls_enabled)
        self.action_relink_video.setEnabled(state.video_controls_enabled)
        self.btn_import_subtitles.setEnabled(state.import_enabled)

        if state.primary_command == COMMAND_PAUSE:
            command = self.btn_pause_run
        elif state.primary_command == COMMAND_EXPORT:
            command = self.export_command
            command.setText(state.export_command_label)
            command.setEnabled(state.export_command_enabled)
        else:
            command = self.btn_translate
        previous = self.command_stack.currentWidget()
        had_focus = previous is not None and previous.hasFocus()
        if previous is not command:
            self.command_stack.setCurrentWidget(command)
            if had_focus:
                command.setFocus(Qt.OtherFocusReason)
        count = state.selected_row_count
        self.preview_selection_label.setText(f"已选 {count} 行" if count else "未选择字幕")
        self.btn_delete_selected.setVisible(count > 0)
        self.btn_delete_selected.setEnabled(count > 0 and state.editable)
        self.btn_retranslate_selected.setToolTip(
            f"重新翻译选中的 {count} 行字幕" if count else "请先在表格中选择要重译的字幕行"
        )

    def _render_document_header(self, state: TranslationPageState) -> None:
        self.translation_document_title_label.setText(state.document_title)
        self.translation_document_title_label.setToolTip(state.document_path)
        self.action_copy_document_path.setEnabled(bool(state.document_path))
        self.action_open_document_folder.setEnabled(bool(state.document_path))
        self.current_document_progress_label.setText(state.current_progress_text)
        summary = self.translation_document_metadata_summary
        if summary.isHidden() == state.document_header_visible:
            summary.setVisible(state.document_header_visible)

    def _render_video(self, state: TranslationPageState) -> None:
        video = state.video
        if video == self._rendered_video:
            return
        self._rendered_video = video
        button = self.translation_video_button
        menu = self.video_menu
        menu.clear()
        self.video_candidate_actions = ()
        if video is None:
            button.hide()
            button.setToolTip("")
            return
        button.setText(video.label)
        details = [video.status_text]
        details += [line for line in video.tooltip.splitlines()
                    if line and line not in details and line != video.state]
        button.setToolTip("\n".join(details))
        button.setAccessibleDescription(video.status_text)
        status = menu.addAction(video.status_text)
        status.setEnabled(False)
        if video.video_path:
            path = menu.addAction(video.video_path)
            path.setToolTip(video.video_path)
            path.setEnabled(False)
        if len(video.candidates) > 1:
            menu.addSeparator()
            group = QActionGroup(menu)
            group.setExclusive(True)
            actions = []
            for text, candidate in video.candidates:
                action = menu.addAction(text)
                action.setCheckable(True)
                action.setChecked(candidate == video.selected_path)
                action.setData(candidate)
                action.setToolTip(candidate)
                group.addAction(action)
                action.triggered.connect(
                    lambda _checked=False, value=candidate: self._choose_video(value)
                )
                actions.append(action)
            self.video_candidate_actions = tuple(actions)
        menu.addSeparator()
        menu.addAction(self.action_relink_video)
        button.show()

    def _choose_video(self, path: str) -> None:
        if path and (self._state.video is None or path != self._state.video.selected_path):
            self.videoCandidateChosen.emit(path)

    def _export_scope(self) -> None:
        self.exportRequested.emit(
            self.EXPORT_ALL if self.scope() == SCOPE_ALL_PENDING else self.EXPORT_TRANSLATED
        )

    def toggle_log(self) -> None:
        visible = self.log_toggle_btn.isChecked()
        set_animated_visible(self.log_drawer, visible)
        self.log_toggle_btn.setText("日志 ▾" if visible else "日志 ▸")

    def set_preview_visible(self, visible: bool) -> None:
        self.preview_group.setVisible(visible)
        self._content_placeholder.setVisible(not visible)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = tuple(
            url.toLocalFile()
            for url in event.mimeData().urls()
            if url.isLocalFile() and url.toLocalFile()
        )
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class _EmptyDropZone(QWidget):
    """Shown instead of both panes until the first subtitle is imported."""

    importFilesRequested = pyqtSignal()
    importFolderRequested = pyqtSignal()

    _ICON_SIZE = 40

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(8)
        layout.addStretch(1)
        layout.addSpacing(self._ICON_SIZE + 12)
        self.title_label = QLabel("拖入字幕文件或文件夹")
        self.title_label.setObjectName("translationEmptyTitle")
        self.title_label.setAlignment(Qt.AlignCenter)
        self.title_label.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(self.title_label)
        hint = QLabel("导入后在左侧列表切换字幕，翻译并校对后导出")
        hint.setProperty("muted", True)
        hint.setAlignment(Qt.AlignCenter)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addSpacing(8)
        buttons = QHBoxLayout()
        buttons.setSpacing(TOOLBAR_SPACING)
        buttons.addStretch(1)
        self.btn_import_files = PrimaryPushButton("选择字幕文件…")
        apply_primary_button_style(self.btn_import_files)
        self.btn_import_files.clicked.connect(lambda *_: self.importFilesRequested.emit())
        self.btn_import_folder = PushButton("选择文件夹…")
        self.btn_import_folder.clicked.connect(lambda *_: self.importFolderRequested.emit())
        buttons.addWidget(self.btn_import_files)
        buttons.addWidget(self.btn_import_folder)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self._title_layout = layout

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        colors = swiss_colors()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        frame = QRectF(self.rect()).adjusted(16.5, 16.5, -16.5, -16.5)
        pen = QPen(QColor(colors.line), 1, Qt.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(frame, 8, 8)
        top = self.title_label.y() - 12 - self._ICON_SIZE
        icon_rect = QRectF((self.width() - self._ICON_SIZE) / 2, top,
                           self._ICON_SIZE, self._ICON_SIZE)
        LineIcon.FOLDER.render(painter, icon_rect, stroke=colors.accent)
        painter.end()


class _NoticeBar(QWidget):
    """One line under the command bar for source, restore and save problems."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._notice: PageNotice | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 6)
        self.label = ElidingLabel("")
        self.label.setObjectName("translationNoticeText")
        self.label.setContentsMargins(14, 5, 10, 5)
        layout.addWidget(self.label)
        self.setAccessibleName("字幕提示")

    def notice(self) -> PageNotice | None:
        return self._notice

    def kind(self) -> str:
        return self._notice.kind if self._notice is not None else ""

    def text(self) -> str:
        return self.label.text()

    def set_notice(self, notice: PageNotice | None) -> None:
        if notice == self._notice:
            return
        self._notice = notice
        if notice is None:
            self.label.setText("")
            self.setToolTip("")
            self.label.setToolTip("")
            self.hide()
            return
        self.label.setText(notice.text)
        tooltip = "\n".join(part for part in (notice.text, notice.tooltip) if part)
        self.setToolTip(tooltip)
        self.label.setToolTip(tooltip)
        self.setAccessibleDescription(notice.text)
        self.show()
        self.update()

    def paintEvent(self, event) -> None:
        if self._notice is None:
            return
        colors = swiss_colors()
        if self._notice.kind == NOTICE_ERROR:
            fill, marker = colors.danger_soft, colors.danger
        elif self._notice.kind == NOTICE_WARNING:
            fill, marker = colors.soft, colors.accent
        else:
            fill, marker = colors.hover, colors.muted
        margins = self.layout().contentsMargins()
        rect = QRectF(self.rect()).adjusted(margins.left(), margins.top(),
                                            -margins.right(), -margins.bottom())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(apply_control_opacity(self, fill))
        painter.drawRoundedRect(rect, 6, 6)
        painter.setBrush(QColor(marker))
        painter.drawRoundedRect(QRectF(rect.left() + 5, rect.top() + 6, 3, rect.height() - 12),
                                1.5, 1.5)
        painter.end()


class _StatusSegment(QObject):
    """One piece of the status summary, written through the old label API."""

    changed = pyqtSignal()

    def __init__(self, text: str = "", parent=None, *, visible: bool = True) -> None:
        super().__init__(parent)
        self._text = str(text or "")
        self._visible = visible

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        text = str(text or "")
        if text != self._text:
            self._text = text
            self.changed.emit()

    def clear(self) -> None:
        self.setText("")

    def setVisible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible != self._visible:
            self._visible = visible
            self.changed.emit()

    def show(self) -> None:
        self.setVisible(True)

    def hide(self) -> None:
        self.setVisible(False)

    def isVisible(self) -> bool:
        return self._visible

    def isHidden(self) -> bool:
        return not self._visible


class _CommandBar(QWidget):
    """Document header, selected-row actions and view actions in one bar.

    The arrangement is chosen from the widths of every group, including the
    selected-row actions while they are hidden, so selecting rows never makes
    the bar (and the table below it) change height.
    """

    _DOCUMENT_MIN_WIDTH = 240

    def __init__(self, document_group, selection_group, view_group, parent=None):
        super().__init__(parent)
        self._document_group = document_group
        self._selection_group = selection_group
        self._view_group = view_group
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(12, 4, 12, 4)
        self._grid.setHorizontalSpacing(TOOLBAR_SPACING * 2)
        self._grid.setVerticalSpacing(4)
        self._mode = None
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def refresh_layout(self):
        self._arrange()

    def _actions_width(self) -> int:
        width = 0
        for group in (self._selection_group, self._view_group):
            layout = group.layout()
            for index in range(layout.count()):
                widget = layout.itemAt(index).widget()
                if widget is not None:
                    width += widget.sizeHint().width() + layout.spacing()
        return width + self._grid.horizontalSpacing()

    def _arrange(self):
        margins = self._grid.contentsMargins()
        available = self.width() - margins.left() - margins.right()
        required = (self._DOCUMENT_MIN_WIDTH + self._grid.horizontalSpacing()
                    + self._actions_width())
        mode = "wide" if required <= available else "compact"
        if mode == self._mode:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        for column in range(4):
            self._grid.setColumnStretch(column, 0)
        if mode == "wide":
            self._grid.addWidget(self._document_group, 0, 0)
            self._grid.setColumnStretch(0, 1)
            self._grid.addWidget(self._selection_group, 0, 1, Qt.AlignRight | Qt.AlignVCenter)
            self._grid.addWidget(self._view_group, 0, 2, Qt.AlignRight | Qt.AlignVCenter)
        else:
            self._grid.addWidget(self._document_group, 0, 0, 1, 3)
            self._grid.addWidget(self._selection_group, 1, 0, Qt.AlignLeft | Qt.AlignVCenter)
            self._grid.setColumnStretch(1, 1)
            self._grid.addWidget(self._view_group, 1, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._mode = mode


class _StatusRow(QWidget):
    """Status summary on the left; the primary command always stays rightmost."""

    _SUMMARY_MIN_WIDTH = 220

    def __init__(self, summary_group, controls, parent=None):
        super().__init__(parent)
        self._summary_group = summary_group
        self._controls = controls
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(12, 4, 12, 4)
        self._grid.setHorizontalSpacing(TOOLBAR_SPACING * 2)
        self._grid.setVerticalSpacing(4)
        self._mode = None
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self):
        margins = self._grid.contentsMargins()
        available = self.width() - margins.left() - margins.right()
        controls_width = max(
            self._controls.minimumSizeHint().width(),
            self._controls.sizeHint().width(),
        )
        required = self._SUMMARY_MIN_WIDTH + self._grid.horizontalSpacing() + controls_width
        mode = "wide" if required <= available else "compact"
        if mode == self._mode:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        if mode == "wide":
            self._grid.addWidget(self._summary_group, 0, 0)
            self._grid.addWidget(self._controls, 0, 1, Qt.AlignRight | Qt.AlignVCenter)
        else:
            self._grid.addWidget(self._summary_group, 0, 0, 1, 2)
            self._grid.addWidget(self._controls, 1, 0, 1, 2, Qt.AlignRight | Qt.AlignVCenter)
        self._grid.setColumnStretch(0, 1)
        self._mode = mode


class _WorkspaceProgressLabel(ElidingLabel):
    """Keep complete progress text available while allowing compact rendering."""

    def __init__(self, text: str = "", parent=None, *, preferred_width: int | None = None):
        self._preferred_width = preferred_width
        super().__init__("", parent)
        self.setMinimumWidth(0)
        self.setText(text)

    def setText(self, text: str) -> None:
        full_text = str(text or "")
        super().setText(full_text)
        self.setAccessibleDescription(full_text)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        size = super().sizeHint()
        if self._preferred_width is not None:
            return QSize(self._preferred_width, size.height())
        return size
