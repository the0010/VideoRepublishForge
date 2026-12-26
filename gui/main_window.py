from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import os
import re
from datetime import datetime

from subforge_app.local_data_paths import APP_ICON_PATH as _APP_ICON_PATH
# 历史键，故意不改名——改了旧窗口状态与用户配置全部读不到。
_QSETTINGS_ORG = "SubForge"
_QSETTINGS_APP = "MainWindow"
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt, QSize, QPoint, QRect, pyqtSignal as Signal, QSettings, QTimer
from PyQt5.QtGui import QColor, QGuiApplication, QIcon, QPainter
from PyQt5.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLayout,
    QMainWindow,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from qfluentwidgets import (
    EditableComboBox,
    FluentStyleSheet,
    InfoBar,
    NavigationItemPosition,
    PushButton,
    Theme,
    isDarkTheme,
    qconfig,
)
from gui.directional_stacked_widget import DirectionalStackedWidget
from gui.animated_visibility import set_disclosure_motion
from qfluentwidgets.common.style_sheet import setCustomStyleSheet
from PyQt5 import sip

from core.llm.types import APIConfig, resolved_backup_provider
from core.bili_recommendations import VideoSubmissionRecommendation
from core.subtitle_checks import (
    DEFAULT_DICTIONARY_ID,
    DEFAULT_DICTIONARY_IDS,
    SubtitleSnapshot,
)
from core.terms.prompt_policy import (
    GLOSSARY_MODE_PRE_PROMPT_POST,
    GLOSSARY_MODE_PROMPT_ONLY,
    GLOSSARY_MODE_REPLACE_ONLY,
    PolicyConfig,
    enabled_pre_replace_rules,
    migrate_glossary_mode,
)
from core.terms.presets import DEFAULT_PRESET_ID, TermPresetCatalog, TermTables
from subforge_app.glossary_manager import GlossaryManager
from gui.fluent_theme import (
    apply_danger_button_style,
    apply_local_qss,
    refresh_background_styles,
    get_accent_color,
    set_fluent_accent_color,
    set_fluent_theme,
    theme_change_notifier,
    toggle_theme,
)
from gui.fluent_dialogs import FileDialog, ask, exec_modal
from gui.native_title_bar import apply_native_title_bar_theme, install_native_title_bar_sync
from gui.window_backdrop import WindowBackdropController, backdrop_tint, existing_window_handle
from gui.window_background import WindowBackgroundImage
from gui.line_icons import LineIcon
from gui.design_tokens import swiss_colors
from subforge_app.accent_colors import DEFAULT_ACCENT_COLOR
from gui.font_weight import font_bold_enabled, set_font_bold
from gui.swiss_navigation import SwissNavigationBar
from gui.appearance_presets import APPEARANCE_PRESETS
from gui.window_input_watchdog import install_window_input_watchdog
from gui.ansi_log import append_ansi_log
from gui.subtitle_table import (
    DEFAULT_VISIBLE_LINES,
)
from subforge_app.proper_noun_manager import ProperNounManager
from subforge_app.speech.contracts import SourceCue
from subforge_app.translator import (
    BATCH_MODE_CHARS,
    BATCH_MODE_FIXED,
    BATCH_MODE_TOKENS,
    BatchConfig,
    TranslateConfig,
)

from gui.glossary_dialog import GlossaryDialog
from gui.common_word_warning import approve_glossary
from core.terms.glossary_save import commit_glossary
from gui.proper_noun_dialog import ProperNounDialog
from gui.subtitle_check_dialog import SubtitleCheckDialog
from gui.pages.online_video_page import OnlineVideoPage
from gui.pages.bili_upload_page import BiliUploadPage
from gui.pages.settings_page import (
    BUILD_STEPS as SETTINGS_BUILD_STEPS,
    WINDOW_BACKGROUND_IMAGE_CARD_HINT,
    WINDOW_TRANSPARENCY_CARD_HINT,
    SettingsPage,
)
from gui.pages.terms_page import CHECK_SUBTITLES_LABEL, ask_preset_name
from media_sink.settings import load_upload_settings
from gui.pages.whisper_transcribe_page import (
    BUILD_STEPS as WHISPER_BUILD_STEPS,
    WhisperTranscribePage,
)
from gui.worker import (
    FilenameTranslateWorker,
    SubtitleCheckWorker,
    normalize_path,
)
from subforge_app import logging_setup
from subforge_app import performance_trace
from subforge_app.run_snapshot import TranslationRunSnapshot
from subforge_app.user_settings import (
    UserSettingsStore,
    default_user_settings,
)

# 窗口最小尺寸。落在这里而不是文件头那片常量区，是因为它要用 QSize，import 在那之后。
# 2.2(PyQt5, dpr=1.0) 时代写的是 setMinimumSize(1200, 920)，那时逻辑像素就是物理像素；
# PySide6 时代 dpr=1.5 把同样两个数字变成 1800x1380 物理，下限被悄悄放大了 2.25 倍。
# 回到 PyQt5（Qt 5.15，默认 dpr=1.0）后语义又回到 2.2 时代，这里保留折算过的值：
# 窗口默认观感比 2.2 小一圈是预期内的（迁移计划 v2.2 决策 4）。
# 真实下限是 max(这个值, 布局 minimumSizeHint)，实测 hint 约 797x564，不会顶穿。
_MIN_WINDOW_SIZE = QSize(800, 620)

#: 启动第二段：`MainWindow._init_ui()` 之后按顺序跑的步骤。每项是 `(方法名, *实参)`。
#:
#: 顺序是硬依赖，不能重排：在线视频页的构造签名要 whisper 页实例；视频投稿页接
#: 前两页的 `metadata_discovered`；主题按钮与「设置」导航项共用 `bottomLayout`；
#: `_finish_startup` 里的设置回填与跨页接线读的是设置页控件。
#:
#: 同步构造一次跑完（`complete_startup`），延迟启动则一步一轮事件循环
#: （`_begin_deferred_startup`）——两条路径执行的是同一张表，顺序完全相同。
#:
#: 粒度是这张表唯一要拿捏的东西：决定观感的不是补建总时长，而是最长的那一步——
#: 那一步有多长，窗口就有多久不重绘、拖不动。所以两个大页（语音转字幕的五个子页、
#: 设置的各个分栏）都摊成了一步一块，本机实测最长的一步从 1.6 秒降到 0.2 秒上下。
#: 往这张表里加东西时请照此办理：单步超过约 0.25 秒就该继续拆。
_STARTUP_STEPS = (
    ("_build_whisper_transcribe_page",),
    *(("_build_whisper_step", step) for step in WHISPER_BUILD_STEPS),
    ("_finish_whisper_transcribe_page",),
    ("_build_online_video_page",),
    ("_build_bili_upload_page",),
    ("_build_settings_page",),
    *(("_build_settings_step", step) for step in SETTINGS_BUILD_STEPS),
    ("_finish_settings_page",),
    ("_register_settings_page",),
    ("_finish_startup",),
)

#: 每个启动步骤读的「上一步产物」。某一页构造失败后，依赖它的步骤再跑只会把同一个
#: 失败放大成一串 AttributeError（还会顺手掩盖第一现场），所以缺依赖时直接跳过并
#: 记账，由 `_finish_startup` 统一交代（N-11）。
#: 这里只列结构性依赖（页面对象本身），不列控件——控件缺失属于该页自己的失败。
_STARTUP_STEP_REQUIRES: dict[str, tuple[str, ...]] = {
    "_build_whisper_step": ("whisper_transcribe_page",),
    "_finish_whisper_transcribe_page": ("whisper_transcribe_page",),
    "_build_online_video_page": ("whisper_transcribe_page",),
    "_build_bili_upload_page": ("online_video_page",),
    "_build_settings_step": ("settings_page",),
    "_finish_settings_page": ("settings_page",),
    "_register_settings_page": ("settings_page",),
}


def _size_tuple(size: QSize) -> tuple:
    """QSize -> (w, h)。PyQt5 的 QSize 没有 PySide6 的 toTuple()，只能自己拆。

    这行是日志格式化的实参，写错不会在导入期暴露：它跑在 QTimer 槽里，而 PyQt5
    对槽里逃出来的 Python 异常是 qFatal + abort（PySide6 只打印栈继续跑），
    所以一个 AttributeError 会直接把进程炸成 0xC0000409。
    """
    return (size.width(), size.height())

LANGUAGES = [
    "English",
    "Simplified Chinese",
    "Traditional Chinese",
    "Japanese",
    "Korean",
    "French",
    "German",
    "Spanish",
    "Portuguese",
    "Russian",
    "Italian",
    "Arabic",
    "Thai",
    "Vietnamese",
    "Indonesian",
]

LANG_CODES = {
    "English": "en",
    "Simplified Chinese": "cn",
    "Traditional Chinese": "tw",
    "Japanese": "ja",
    "Korean": "ko",
    "French": "fr",
    "German": "de",
    "Spanish": "es",
    "Portuguese": "pt",
    "Russian": "ru",
    "Italian": "it",
    "Arabic": "ar",
    "Thai": "th",
    "Vietnamese": "vi",
    "Indonesian": "id",
}

_THEME_ENUM_TO_VALUE = {
    Theme.AUTO: "auto",
    Theme.LIGHT: "light",
    Theme.DARK: "dark",
}


def default_ui_settings() -> dict:
    """Backward-compatible name for the native settings defaults."""
    return default_user_settings()


class ModuleFlowLayout(QLayout):
    """Wraps whole module cards only; internal controls keep normal row layouts."""

    def __init__(self, parent=None, h_spacing: int = 10, v_spacing: int = 10):
        super().__init__(parent)
        self._items = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, test_only: bool):
        margins = self.contentsMargins()
        effective_rect = rect.adjusted(
            margins.left(), margins.top(), -margins.right(), -margins.bottom()
        )
        x = effective_rect.x()
        y = effective_rect.y()
        line_height = 0
        row_items = []
        row_width = 0

        def place_row(items, row_y, height, width):
            if not items:
                return
            extra = max(0, effective_rect.width() - width)
            extra_each = extra // len(items)
            row_x = effective_rect.x()
            for row_item in items:
                hint = row_item.sizeHint()
                item_width = hint.width() + extra_each
                row_item.setGeometry(QRect(QPoint(row_x, row_y), QSize(item_width, height)))
                row_x += item_width + self._h_spacing

        for item in self._items:
            widget = item.widget()
            if widget is not None and not widget.isVisible():
                continue

            hint = item.sizeHint()
            next_x = x + hint.width()
            if next_x - 1 > effective_rect.right() and row_items:
                if not test_only:
                    place_row(row_items, y, line_height, row_width - self._h_spacing)
                x = effective_rect.x()
                y += line_height + self._v_spacing
                row_items = []
                row_width = 0
                line_height = 0

            row_items.append(item)
            row_width += hint.width() + self._h_spacing
            x += hint.width() + self._h_spacing
            line_height = max(line_height, hint.height())

        if row_items and not test_only:
            place_row(row_items, y, line_height, row_width - self._h_spacing)

        return y + line_height - rect.y() + margins.bottom()


class MainWindow(QMainWindow):
    """标准 Windows 标题栏 + qfluentwidgets 左侧导航的主窗口。

    2.3–2.x 时代这里继承 `MSFluentWindow`，窗口是无边框的，自研了一整层
    Win32 边框账本校验/夹取/抖动的纠正链路（约 1,500 行）。回到 PyQt5 时
    连同无边框壳一起删掉了：那条链路修的全是「Qt 的边框账本与系统对不上」，
    而标准标题栏根本没有这个账本——边框由系统画、由系统管。

    窗口底由本类的 `paintEvent` 绘制；支持的 Windows 11 系统可选择 Desktop
    Acrylic 背景，其余系统使用随主题变化的纯色背景。
    标题栏的深/浅仍然跟随应用主题，走 `gui.native_title_bar` 的 DWM 同步。
    """

    log_message_signal = Signal(str)
    startup_settled = Signal()

    @performance_trace.traced("main_window.construct")
    def __init__(self, *, defer_startup: bool = False):
        """构造主窗口。

        `defer_startup=True` 时构造函数只搭出「外壳 + 翻译页」就返回，其余页面
        由事件循环逐个补建。入口通过 :meth:`show_when_ready` 等待设置与会话恢复，
        首次显示时工作区和导航已经可用。

        默认值是 False —— 直接 `MainWindow()` 的调用方（测试、任何外部代码）拿到
        的仍是构造完就整体可用的窗口，属性一个不缺。
        """
        super().__init__()
        self._settings_store = UserSettingsStore()
        appearance = self._settings_store.load()
        self._background_image = WindowBackgroundImage()
        self._background_image.load(appearance.get("window_background_image_path", ""))
        self._background_enabled = appearance.get("window_background_enabled", True)
        self._background_opacity = appearance.get("window_background_opacity", 50)
        self._surface_opacity = appearance.get("window_surface_opacity", 70)
        self._control_opacity = appearance.get("window_control_opacity", 70)
        self._background_blur_radius = appearance.get("window_background_blur_radius", 24)
        self._popup_blur_radius = appearance.get("window_popup_blur_radius", 24)
        self._popup_opacity = appearance.get("window_popup_opacity", 85)
        self.setProperty("_vrfPopupBlurRadius", self._popup_blur_radius)
        self.setProperty("_vrfPopupOpacity", self._popup_opacity)
        background_active = self._background_enabled and self._background_image.is_active
        self.setProperty("_vrfBackgroundActive", background_active)
        self.setProperty("_vrfBackgroundOpacity", self._background_opacity)
        self.setProperty("_vrfSurfaceOpacity", self._surface_opacity)
        self.setProperty("_vrfControlOpacity", self._control_opacity)
        self._background_style_state = (
            background_active, self._surface_opacity if background_active else 100,
            self._control_opacity if background_active else 100,
        )
        self._backdrop_controller = WindowBackdropController(self)
        self._backdrop_controller.prepare()
        self._backdrop_controller.set_suspended(self._background_image.is_active)
        self._backdrop_controller.set_requested_enabled(self._background_enabled)
        self._backdrop_controller.activeChanged.connect(self._on_backdrop_active_changed)
        self._backdrop_controller.stateChanged.connect(self._sync_window_transparency_status)
        self.setWindowTitle("VideoRepublishForge")
        self._apply_app_icon()
        # 真实下限是 max(这个值, 布局 minimumSizeHint)，见 _MIN_WINDOW_SIZE 与
        # _log_minimum_size_floor。无边框时代还要按可用区逐轴取小，那是夹取链路
        # 的前提条件（下限比可用区大时夹取无解），链路删掉后这一层也不需要了。
        self.setMinimumSize(_MIN_WINDOW_SIZE)
        # 原生控件兜底 QSS 挂在窗口上而不是 QApplication 上（见 apply_local_qss）。
        # 在建子控件之前挂好，它们创建时就带上正确的颜色。
        apply_local_qss(self)
        # 导航栏与页面容器要在 _init_ui() 之前就位：addSubInterface 直接往它们上面挂。
        self._init_shell()

        from core.llm import types as llm_types
        self._api_config_save_path = llm_types._DEFAULT_CONFIG_PATH
        self._window_settings_identity = (_QSETTINGS_ORG, _QSETTINGS_APP)
        self.api_config = APIConfig.load()
        self._term_preset_catalog = TermPresetCatalog()
        self._current_term_preset_id = DEFAULT_PRESET_ID
        try:
            initial_terms = self._term_preset_catalog.open(DEFAULT_PRESET_ID)
            self.glossary = initial_terms.glossary
            self.proper_noun_manager = initial_terms.proper_nouns
        except ValueError:
            # 保持旧行为：损坏的默认 terms.json 以只读 manager 启动，不能因为新增
            # 预设入口就让整个应用无法打开。
            logger.exception("默认术语预设加载失败，保留只读术语管理器")
            self.glossary = GlossaryManager()
            self.proper_noun_manager = ProperNounManager()
        # 每个文件最近一次检查请求的 generation token；过期结果直接丢弃。
        self._check_tokens: Dict[str, int] = {}
        self._check_token_seq = 0
        self._use_glossary_preference = True
        self._use_proper_noun_preference = True
        # 用户勾选的词典组合。单独存一份而不是每次从复选框读：镜像目录为空时
        # 一个复选框都建不出来，直接读控件会把用户存过的选择洗成默认值。
        self._spell_dictionary_preference: List[str] = list(DEFAULT_DICTIONARY_IDS)
        self._check_worker: Optional[SubtitleCheckWorker] = None
        # 每条视频标题翻译各自一个 worker：一次 LLM 往返可能耗时数分钟
        # （主 API 超时 180s + 备用 API 重试），全局单例会把整个按钮锁死。
        self._video_title_workers: set[FilenameTranslateWorker] = set()
        self._video_title_workers_by_key: Dict[str, FilenameTranslateWorker] = {}
        self._close_requested = False
        self._close_state_saved = False
        self._session_flush_complete = False
        self._session_flush_pending = False
        self._session_flush_token = 0
        self._explicit_unsaved_exit = False
        self._startup_was_incomplete_on_close = False
        self._gui_log_handler: Optional[logging.Handler] = None
        # 尺寸下限只在第一次显示后记一次账，见 _log_minimum_size_floor
        self._size_floor_logged = False
        # 延迟启动先开放转录页和在线视频页，再创建统一投稿页；这段间隙里发现的
        # 元数据必须暂存，否则无接收者的 Qt 信号会被永久丢弃。
        self._pending_video_metadata: List[Any] = []
        self._pending_video_subtitle_links: List[tuple[str, str, str]] = []
        self.log_message_signal.connect(self._log)

        # 启动第二段的进度游标，见 _STARTUP_STEPS。
        self._startup_step = 0
        self._startup_deferred = bool(defer_startup)
        #: `_finish_startup` 跑完才置位。`_save_ui_settings` 拿它当唯一门禁：
        #: 在它之前设置页控件要么不存在，要么存在但还没经过 `_load_ui_settings`
        #: 回填，值全是构造默认值——那时候写回存储等于把用户配置重置成默认。
        self._startup_complete = False
        self._startup_build_settled = False
        self._startup_settled = False
        self._startup_show_requested = False
        self._startup_activate_requested = False
        self._startup_present_queued = False
        #: 没做成的启动步骤：`(步骤名, 原因)`。非空就意味着这次启动是降级的。
        self._startup_failures: list[tuple[str, str]] = []
        #: 关窗时置位，让补建链条立刻停下来，见 `closeEvent`。
        self._startup_aborted = False
        self._native_title_bar_synced = False

        self._init_ui()
        if defer_startup:
            self._begin_deferred_startup()
        else:
            self.complete_startup()

    # ── 启动分段 ──────────────────────────────────────────────────────────────

    def _begin_deferred_startup(self) -> None:
        """隐藏准备期间按块补建，保留事件循环处理单实例激活和安全退出。"""
        # showMaximized() 会立即曝光未完成的窗口。这里只恢复几何与状态，
        # 原生标题栏等设置回填完再初始化，避免对半棵控件树反复刷新材质。
        self._restore_window_state(show_maximized=False)
        self.workspace_page.setEnabled(False)
        self._schedule_next_startup_step()

    def show_when_ready(self, *, activate: bool = False) -> None:
        """Request one usable first frame; repeated activation waits with it."""
        if self._startup_aborted:
            return
        self._startup_show_requested = True
        self._startup_activate_requested |= activate
        if self._startup_settled:
            self._show_prepared_window()

    def _maybe_finish_startup_preparation(self) -> None:
        if (sip.isdeleted(self) or self._startup_aborted or self._startup_settled
                or not self._startup_build_settled
                or getattr(self.translation_controller, "_workspace_restoring", False)):
            return
        self._startup_settled = True
        performance_trace.mark("startup.prepared")
        self.startup_settled.emit()
        if self._startup_show_requested and not self._startup_present_queued:
            self._startup_present_queued = True
            QTimer.singleShot(0, self._show_prepared_window)

    def _show_prepared_window(self) -> None:
        self._startup_present_queued = False
        if (sip.isdeleted(self) or self._startup_aborted or not self._startup_settled
                or not self._startup_show_requested):
            return
        activate = self._startup_activate_requested
        self._startup_show_requested = False
        self._startup_activate_requested = False
        # Establish the final native material and polish before the first Show;
        # its queued WinIdChange application is now an idempotent no-op.
        self._install_native_title_bar_sync()
        self.winId()
        self._backdrop_controller.set_requested_enabled(self._background_enabled)
        self.ensurePolished()
        if activate and self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive)
        self.show()
        if activate:
            self.raise_()
            self.activateWindow()

    def _schedule_next_startup_step(self) -> None:
        if self._startup_aborted or self._startup_step >= len(_STARTUP_STEPS):
            return
        QTimer.singleShot(0, self._run_next_startup_step)

    def _run_next_startup_step(self) -> None:
        if sip.isdeleted(self) or self._startup_aborted:
            return
        # 某一页构造失败时也要把链条走下去：最后一步 `_finish_startup` 是解冻翻译页
        # 的地方，链条断在中间的话用户对着一个永久禁用的界面，比缺一页更糟。
        try:
            self._advance_startup_step()
        except Exception:
            logger.exception("延迟启动步骤失败，继续构建其余界面")
        finally:
            self._schedule_next_startup_step()

    def _advance_startup_step(self) -> None:
        if self._startup_step >= len(_STARTUP_STEPS):
            return
        name, *args = _STARTUP_STEPS[self._startup_step]
        # 游标先推进再执行：某一步抛异常时下一轮不会卡在同一步上反复重试。
        self._startup_step += 1
        missing = tuple(
            dependency
            for dependency in _STARTUP_STEP_REQUIRES.get(name, ())
            if getattr(self, dependency, None) is None
        )
        if missing:
            self._record_startup_failure(name, f"缺少 {'、'.join(missing)}")
            return
        try:
            with performance_trace.span(f"startup.{name}"):
                getattr(self, name)(*args)
        except Exception as error:
            self._record_startup_failure(name, f"{type(error).__name__}: {error}")
            raise

    def _record_startup_failure(self, step: str, detail: str) -> None:
        """记下没做成的那一步。收尾时要靠它交代降级状态，而不是留一个空界面。"""
        logger.error("启动步骤 %s 未完成：%s", step, detail)
        self._startup_failures.append((step, detail))

    def complete_startup(self) -> None:
        """把启动第二段剩下的步骤一次跑完。

        同步构造（测试与任何直接 `MainWindow()` 的调用方）走这条；延迟启动时
        它是兜底——需要在补建完成前访问设置页控件的代码调用它即可，已经跑过的
        步骤不会重跑。
        """
        while self._startup_step < len(_STARTUP_STEPS):
            self._advance_startup_step()

    def _install_native_title_bar_sync(self) -> None:
        """标题栏跟随主题只装一次：延迟启动时它在第一段就装好了。"""
        if self._native_title_bar_synced:
            return
        self._native_title_bar_synced = True
        install_native_title_bar_sync(self)

    def _on_input_watchdog_healed(self, detail: str) -> None:
        logger.error("%s", detail)
        self._log("检测到窗口输入被意外禁用，已自动恢复（详情见日志文件）。")

    def _init_shell(self) -> None:
        """搭出「左导航 + 右页面栈」的窗口骨架。

        无边框时代这一步由 `MSFluentWindow.__init__` 代劳；标准标题栏下
        `QMainWindow` 只给一个空的中央区，导航栏与页面栈要自己拼。控件用的仍是
        qfluentwidgets 原来那两个（`NavigationBar` / `StackedWidget`），所以外观、
        动画、以及 `addSubInterface` / `switchTo` / `stackedWidget` /
        `navigationInterface` 这几个对外名字都跟原来一致——设置页与测试都按这些
        名字接线（见 `gui/pages/settings_page.py` 的返回工作台按钮）。
        """
        container = QWidget(self)
        container.setObjectName("mainShellContainer")
        self.setCentralWidget(container)

        self.navigationInterface = SwissNavigationBar(self)

        self.page_container = QWidget(container)
        self.page_container.setObjectName("swissPageContainer")
        self.page_container.setAttribute(Qt.WA_StyledBackground, True)
        self._apply_page_container_background()

        page_layout = QVBoxLayout(self.page_container)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        self.stackedWidget = DirectionalStackedWidget(self.page_container)
        self.stackedWidget.setObjectName("swissPageStack")
        self.stackedWidget.view.setObjectName("swissPageStackView")
        # StackedWidget 的表面色（半透明白/黑）由这张样式表给，页面级 QSS 里那句
        # 「页面背景 transparent」透出来的就是它，再往下才是本窗口画的不透明底。
        FluentStyleSheet.FLUENT_WINDOW.apply(self.stackedWidget)
        setCustomStyleSheet(
            self.stackedWidget,
            "QFrame#swissPageStack { background-color: transparent; border: none; border-radius: 0px; }",
            "QFrame#swissPageStack { background-color: transparent; border: none; border-radius: 0px; }",
        )
        setCustomStyleSheet(
            self.stackedWidget.view,
            "QWidget#swissPageStackView { background-color: transparent; border: none; border-radius: 0px; }",
            "QWidget#swissPageStackView { background-color: transparent; border: none; border-radius: 0px; }",
        )
        page_layout.addWidget(self.stackedWidget, 1)

        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.navigationInterface)
        layout.addWidget(self.page_container, 1)

    def _cap_button(self, button, width: int = 150):
        button.setMaximumWidth(width)
        button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        return button

    def _apply_app_icon(self) -> None:
        if _APP_ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(_APP_ICON_PATH)))

    def _apply_danger(self, button) -> None:
        """Register a danger button with Fluent's theme-aware style manager."""
        apply_danger_button_style(button)

    def _finish_settings_transition(self) -> None:
        settings_page = getattr(self, "settings_page", None)
        if settings_page is not None and hasattr(settings_page, "finish_transitions"):
            settings_page.finish_transitions()

    def _on_theme_changed(self) -> None:
        """主题切换后刷新所有依赖内联色的界面元素。"""
        self.stackedWidget.finishTransition()
        self._finish_settings_transition()
        self._apply_page_container_background()
        self._update_theme_toggle_button()
        self._sync_theme_combo()
        self._sync_accent_color_picker()
        try:
            form = getattr(self, "api_settings_form", None)
            if form is not None:
                form.refresh_theme_colors()
        except Exception:
            pass
        # 整表换色排到下一轮事件循环再做。它是这条链路上唯一跟字幕条数成正比的
        # 活儿，几千条时要几百毫秒；夹在中间会把后面的背景/背板一起顶后面，切换
        # 看着就是「控件先变、底色后变」。让这一帧先把窗口画出来，表随后跟上。
        QTimer.singleShot(0, self._recolor_preview_table)

    def _sync_accent_color_picker(self) -> None:
        picker = getattr(self, "accent_color_picker", None)
        if picker is not None:
            picker.set_color(get_accent_color())
        combo = getattr(self, "accent_preset_combo", None)
        if combo is not None:
            index = next((i for i in range(1, combo.count())
                          if combo.itemData(i).color == get_accent_color()), 0)
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(index)
            combo.blockSignals(blocked)

    def _on_accent_preset_changed(self, _index: int) -> None:
        preset = self.accent_preset_combo.currentData()
        if preset is not None:
            self._on_accent_color_changed(preset.color)

    def _on_accent_color_changed(self, color: str) -> None:
        changed = set_fluent_accent_color(color)
        self._commit_accent_color_change(changed)

    def _commit_accent_color_change(self, changed: bool) -> None:
        self._sync_accent_color_picker()
        if not changed or not self._startup_complete or self._startup_aborted:
            return
        data = self._settings_store.load()
        data["accent_color"] = get_accent_color()
        self._settings_store.save(data)

    def _on_font_bold_changed(self, enabled: bool) -> None:
        set_font_bold(QApplication.instance(), enabled)
        self.workspace_page.preview_table.refresh_row_height()
        if not self._startup_complete or self._startup_aborted:
            return
        data = self._settings_store.load()
        data["font_bold"] = enabled
        self._settings_store.save(data)

    def _recolor_preview_table(self) -> None:
        """按新主题重算预览表的行内色。

        标记底色按主题现算（flag_color 等读 isDarkTheme），重发一次 dataChanged
        就能整表换色，同时保留选中行、滚动位置与编辑状态。
        """
        try:
            model = getattr(self.workspace_page, "preview_model", None)
            if model is not None and model.document is not None:
                # 主题可能带来字体变化，行高按新字体重算一次（O(1)，不看内容）。
                self.workspace_page.preview_table.refresh_row_height()
                model.refresh_all()
        except Exception:
            pass

    def _toggle_theme(self) -> None:
        """在浅色与深色主题之间切换，并在关闭时持久化选择。"""
        toggle_theme()

    # ── 窗口壳：导航接线与背板 ────────────────────────────────────────────────

    def addSubInterface(
        self,
        interface: QWidget,
        icon,
        text: str,
        selectedIcon=None,
        position=NavigationItemPosition.TOP,
        isTransparent: bool = False,
    ):
        """把一个页面注册成导航项 + 页面栈的一页。

        签名与 `MSFluentWindow.addSubInterface` 保持一致，调用方（`_init_ui`）
        因此一行都不用改。实现照抄它那一份，只去掉 `qrouter`——返回按钮是
        `NavigationInterface` 才有的东西，`NavigationBar` 上没有任何入口会用到
        路由历史，留着只是白记一份账。
        """
        route_key = interface.objectName()
        if not route_key:
            raise ValueError("The object name of `interface` can't be empty string.")

        interface.setProperty("isStackedTransparent", isTransparent)
        self.stackedWidget.addWidget(interface)

        item = self.navigationInterface.addItem(
            routeKey=route_key,
            icon=icon,
            text=text,
            onClick=lambda: self.switchTo(interface),
            selectedIcon=selectedIcon,
            position=position,
        )

        if self.stackedWidget.count() == 1:
            self.stackedWidget.currentChanged.connect(self._on_current_interface_changed)
            self.navigationInterface.setCurrentItem(route_key)

        self._update_stacked_background()
        return item

    def switchTo(self, interface: QWidget) -> None:
        """切到某一页。`gui/pages/settings_page.py` 的「返回工作台」按钮用它。"""
        self.stackedWidget.setCurrentWidget(interface, popOut=False)

    def _on_current_interface_changed(self, index: int) -> None:
        widget = self.stackedWidget.widget(index)
        if widget is None:
            return
        self.navigationInterface.setCurrentItem(widget.objectName())
        self._update_stacked_background()

    def _update_stacked_background(self) -> None:
        """把当前页的 `isStackedTransparent` 反映到页面栈自己的样式属性上。

        照搬 `FluentWindowBase._updateStackedBackground`：属性值变了才 setStyle，
        每次切页都重刷一遍样式在页面多的时候是白花钱。
        """
        current = self.stackedWidget.currentWidget()
        if current is None:
            return
        is_transparent = current.property("isStackedTransparent")
        if bool(self.stackedWidget.property("isTransparent")) == bool(is_transparent):
            return
        self.stackedWidget.setProperty("isTransparent", is_transparent)
        self.stackedWidget.setStyle(QApplication.style())

    def _window_background_color(self) -> QColor:
        if self._backdrop_controller.is_active:
            return backdrop_tint(isDarkTheme(), self._background_opacity)
        return QColor(swiss_colors().background)

    def _apply_page_container_background(self) -> None:
        transparent = self.property("_vrfBackgroundActive")
        background = "transparent" if transparent else swiss_colors().background
        qss = f"QWidget#swissPageContainer {{ background-color: {background}; }}"
        if self.page_container.styleSheet() != qss:
            self.page_container.setStyleSheet(qss)

    def _on_backdrop_active_changed(self, _active: bool) -> None:
        self._refresh_background()

    def _refresh_background(self) -> None:
        if hasattr(self, "stackedWidget"):
            self.stackedWidget.finishTransition()
        self._finish_settings_transition()
        active = ((self._background_enabled and self._background_image.is_active)
                  or self._backdrop_controller.is_active)
        properties = {
            "_vrfBackgroundActive": active,
            "_vrfBackgroundOpacity": self._background_opacity,
            "_vrfSurfaceOpacity": self._surface_opacity,
            "_vrfControlOpacity": self._control_opacity,
            "_vrfPopupBlurRadius": self._popup_blur_radius,
            "_vrfPopupOpacity": self._popup_opacity,
        }
        for name, value in properties.items():
            if self.property(name) != value:
                self.setProperty(name, value)
        # Wallpaper/desktop tint is painted by this window. Only the effective
        # foreground fill settings require rebuilding descendant styles; hidden
        # fine-tuning values do not affect an opaque window at all.
        style_state = (active, self._surface_opacity if active else 100,
                       self._control_opacity if active else 100,
                       self._popup_blur_radius, self._popup_opacity)
        if style_state != getattr(self, "_background_style_state", None):
            self._background_style_state = style_state
            refresh_background_styles(self)
        if hasattr(self, "page_container"):
            self._apply_page_container_background()
        navigation = getattr(self, "navigationInterface", None)
        if navigation is not None:
            navigation.update()
        # Native caption colors depend on the material and HWND, not its tint
        # strength. Theme changes have their own native-title-bar subscription.
        hwnd = existing_window_handle(self)
        title_state = (hwnd, self._backdrop_controller.is_active)
        if hwnd and title_state != getattr(self, "_background_title_state", None):
            self._background_title_state = title_state
            apply_native_title_bar_theme(self)
        self.update()
        self._sync_appearance_controls()

    def _sync_appearance_controls(self) -> None:
        combo = getattr(self, "appearance_preset_combo", None)
        if combo is None:
            return
        key = "focus" if not self._background_enabled else "custom"
        if self._background_enabled and self._control_opacity == 100:
            for preset in APPEARANCE_PRESETS:
                if (self._background_opacity == preset.background_opacity
                        and self._surface_opacity == preset.surface_opacity
                        and self._background_blur_radius == preset.blur_radius
                        and (preset.key != "image" or self._background_image.is_active)):
                    key = preset.key
                    break
        index = combo.findData(key)
        if combo.currentIndex() != index:
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(index)
            combo.blockSignals(blocked)
        descriptions = {
            "focus": "纯色背景，适合长时间翻译与校对；图片和细调值保留。",
            "custom": "使用当前细调值；在「背景与材质」中调整。",
            **{preset.key: preset.description for preset in APPEARANCE_PRESETS},
        }
        if self.appearance_preset_card.contentLabel.text() != descriptions[key]:
            self.appearance_preset_card.setContent(descriptions[key])
        status = (self._backdrop_controller.status_text if self._background_enabled else "使用纯色背景；已选图片和细调值保留。")
        if self._background_enabled and self._background_image.is_active:
            status = "图片已生效；图片铺满窗口，使用当前透明度。"
        elif self._background_image.path and not self._background_image.is_active:
            status = self._background_image.status + "\n" + status
        if self.appearance_status_card.contentLabel.text() != status:
            self.appearance_status_card.setContent(status)

    def _on_appearance_preset_changed(self, _index: int) -> None:
        key = self.appearance_preset_combo.currentData()
        if key == "custom":
            self.appearance_preset_card.setContent("保留当前外观；在「背景与材质」中调整。")
            return
        if key == "image" and not self._background_image.is_active:
            self._on_appearance_image_select()
            self._sync_appearance_controls()
            return
        self._apply_appearance_recipe(key)

    def _apply_appearance_recipe(self, key: str) -> None:
        preset = next((p for p in APPEARANCE_PRESETS if p.key == key), None)
        if key != "focus" and preset is None:
            return
        self._background_enabled = key != "focus"
        if preset is not None:
            self._background_opacity = preset.background_opacity
            self._surface_opacity = preset.surface_opacity
            self._control_opacity = 100
            self._background_blur_radius = preset.blur_radius
            self._sync_background_opacity_controls()
            self._sync_surface_opacity_controls()
            self._sync_control_opacity_controls()
            blocked = self.window_background_blur_spin.blockSignals(True)
            self.window_background_blur_spin.setValue(self._background_blur_radius)
            self.window_background_blur_spin.blockSignals(blocked)
        self._backdrop_controller.set_requested_enabled(self._background_enabled)
        self._refresh_background()
        self._sync_window_transparency_status()
        self._save_background_settings()

    def _on_appearance_image_select(self) -> None:
        path, _ = FileDialog.getOpenFileName(
            self, "选择窗口背景图片（原位读取，不复制）", self._background_image.path,
            "图片 (*.png *.jpg *.jpeg *.bmp *.webp *.gif *.tif *.tiff);;所有文件 (*)",
        )
        if path:
            self._load_background_image(os.path.abspath(path))
            if self._background_image.is_active:
                self._apply_appearance_recipe("image")
            else:
                self._save_background_settings()

    def _on_reduce_motion_changed(self, enabled: bool) -> None:
        set_disclosure_motion(self, not enabled)
        self.stackedWidget.setAnimationEnabled(not enabled)
        self.workspace_page.set_task_animation_enabled(not enabled)
        if self._startup_complete and not self._startup_aborted:
            data = self._settings_store.load()
            data["reduce_motion"] = enabled
            self._settings_store.save(data)

    def _sync_window_transparency_status(self) -> None:
        # 「关闭后保留细调值」已写在卡片说明里，关闭时只说当前生效的背景。
        status = (self._backdrop_controller.status_text if self._background_enabled else
                  "背景效果已关闭，使用纯色背景。")
        switch = getattr(self, "window_transparency_switch", None)
        if switch is not None:
            blocked = switch.blockSignals(True)
            switch.setChecked(self._background_enabled)
            switch.blockSignals(blocked)
        card = getattr(self, "window_transparency_card", None)
        if card is not None:
            content = WINDOW_TRANSPARENCY_CARD_HINT + "\n" + status
            if card.contentLabel.text() != content:
                card.setContent(content)
        image_card = getattr(self, "window_background_image_card", None)
        if image_card is not None:
            image_status = self._background_image.status
            if not self._background_image.path:
                # 还没选图片时用卡片说明代替“未选择图片。”，路径框本身就是空的。
                image_status = WINDOW_BACKGROUND_IMAGE_CARD_HINT
            elif not self._background_enabled and self._background_image.is_active:
                image_status = "图片已读取，背景效果关闭时暂停显示；原路径已保留。"
            content = image_status + "\n" + status
            if image_card.contentLabel.text() != content:
                image_card.setContent(content)
        path_edit = getattr(self, "window_background_image_edit", None)
        if path_edit is not None:
            path_edit.setText(self._background_image.path)
            path_edit.setToolTip(self._background_image.path)
            self.window_background_reload_button.setEnabled(bool(self._background_image.path))
            self.window_background_clear_button.setEnabled(bool(self._background_image.path))
        self._sync_appearance_controls()

    def _on_window_transparency_changed(self, enabled: bool) -> None:
        self._background_enabled = enabled
        self._backdrop_controller.set_requested_enabled(enabled)
        self._refresh_background()
        self._sync_window_transparency_status()
        self._save_background_settings()

    def _save_background_settings(self) -> None:
        if not self._startup_complete or self._startup_aborted:
            return
        data = self._settings_store.load()
        data["window_background_enabled"] = self._background_enabled
        data["window_background_opacity"] = self._background_opacity
        data["window_surface_opacity"] = self._surface_opacity
        data["window_control_opacity"] = self._control_opacity
        data["window_background_blur_radius"] = self._background_blur_radius
        data["window_popup_blur_radius"] = self._popup_blur_radius
        data["window_popup_opacity"] = self._popup_opacity
        data["window_background_image_path"] = self._background_image.path
        self._settings_store.save(data)

    def _sync_background_opacity_controls(self) -> None:
        spin = self.window_background_opacity_spin
        blocked = spin.blockSignals(True)
        spin.setValue(self._background_opacity)
        spin.blockSignals(blocked)
        combo = self.window_background_opacity_combo
        index = combo.findData(self._background_opacity)
        blocked = combo.blockSignals(True)
        combo.setCurrentIndex(index if index >= 0 else combo.count() - 1)
        combo.blockSignals(blocked)

    def _on_background_opacity_preset_changed(self, _index: int) -> None:
        value = self.window_background_opacity_combo.currentData()
        if value is None:
            self.window_background_opacity_spin.setFocus()
            self.window_background_opacity_spin.selectAll()
            return
        self._on_background_opacity_changed(value)

    def _on_background_opacity_changed(self, value: int) -> None:
        if value == self._background_opacity:
            return
        self._background_opacity = value
        self._sync_background_opacity_controls()
        self._refresh_background()
        self._save_background_settings()

    def _load_background_image(self, path: str) -> None:
        self._background_image.load(path)
        self._backdrop_controller.set_suspended(self._background_image.is_active)
        self._refresh_background()
        self._sync_window_transparency_status()

    def _sync_surface_opacity_controls(self) -> None:
        spin = self.window_surface_opacity_spin
        blocked = spin.blockSignals(True)
        spin.setValue(self._surface_opacity)
        spin.blockSignals(blocked)
        combo = self.window_surface_opacity_combo
        index = combo.findData(self._surface_opacity)
        blocked = combo.blockSignals(True)
        combo.setCurrentIndex(index if index >= 0 else combo.count() - 1)
        combo.blockSignals(blocked)

    def _on_surface_opacity_preset_changed(self, _index: int) -> None:
        value = self.window_surface_opacity_combo.currentData()
        if value is None:
            self.window_surface_opacity_spin.setFocus()
            self.window_surface_opacity_spin.selectAll()
            return
        self._on_surface_opacity_changed(value)

    def _on_surface_opacity_changed(self, value: int) -> None:
        if value == self._surface_opacity:
            return
        self._surface_opacity = value
        self._sync_surface_opacity_controls()
        self._refresh_background()
        self._save_background_settings()

    def _on_background_blur_changed(self, radius: int) -> None:
        if radius == self._background_blur_radius:
            return
        self._background_blur_radius = radius
        self.update()
        self._sync_appearance_controls()
        self._save_background_settings()

    def _on_popup_frost_changed(self, _value: int) -> None:
        radius = self.window_popup_blur_spin.value()
        opacity = self.window_popup_opacity_spin.value()
        if (radius, opacity) == (self._popup_blur_radius, self._popup_opacity):
            return
        self._popup_blur_radius, self._popup_opacity = radius, opacity
        self._refresh_background()
        self._save_background_settings()

    def _sync_control_opacity_controls(self) -> None:
        value = self._control_opacity
        spin = self.window_control_opacity_spin
        blocked = spin.blockSignals(True)
        spin.setValue(value)
        spin.blockSignals(blocked)
        combo = self.window_control_opacity_combo
        index = combo.findData(value)
        blocked = combo.blockSignals(True)
        combo.setCurrentIndex(index if index >= 0 else combo.count() - 1)
        combo.blockSignals(blocked)

    def _on_control_opacity_preset_changed(self, _index: int) -> None:
        value = self.window_control_opacity_combo.currentData()
        if value is None:
            spin = self.window_control_opacity_spin
            spin.setFocus()
            spin.selectAll()
            return
        self._on_control_opacity_changed(value)

    def _on_control_opacity_changed(self, value: int) -> None:
        if value == self._control_opacity:
            return
        self._control_opacity = value
        self._sync_control_opacity_controls()
        self._refresh_background()
        self._save_background_settings()

    def _on_background_image_select(self) -> None:
        path, _ = FileDialog.getOpenFileName(
            self, "选择窗口背景图片（原位读取，不复制）", self._background_image.path,
            "图片 (*.png *.jpg *.jpeg *.bmp *.webp *.gif *.tif *.tiff);;所有文件 (*)",
        )
        if path:
            self._load_background_image(os.path.abspath(path))
            if self._background_image.is_active:
                self._background_enabled = True
                self._backdrop_controller.set_requested_enabled(True)
                self._refresh_background()
                self._sync_window_transparency_status()
            self._save_background_settings()

    def _on_background_image_reload(self) -> None:
        self._load_background_image(self._background_image.path)

    def _on_background_image_clear(self) -> None:
        self._load_background_image("")
        self._save_background_settings()

    def nativeEvent(self, event_type, message):
        controller = getattr(self, "_backdrop_controller", None)
        if controller is not None:
            controller.handle_native_event(message)
        return super().nativeEvent(event_type, message)

    def _on_window_background_changed(self, *_args) -> None:
        self.update()

    def paintEvent(self, event):
        """Replace the backing-store background, retaining alpha only for Acrylic."""
        if performance_trace.enabled() and not getattr(self, "_perf_first_paint_marked", False):
            self._perf_first_paint_marked = True
            performance_trace.mark("startup.first_paint")
        super().paintEvent(event)
        painter = QPainter(self)
        if self._background_enabled and self._background_image.is_active:
            self._background_image.paint(painter, self.rect(), QColor(swiss_colors().background),
                                         self._background_opacity, self._background_blur_radius)
            return
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.fillRect(self.rect(), self._window_background_color())

    def _update_theme_toggle_button(self) -> None:
        """使导航栏按钮始终描述下一次主题切换。"""
        button = getattr(self, "theme_toggle_button", None)
        if button is None:
            return
        if isDarkTheme():
            button.setText("开灯")
            button.setToolTip("切换到浅色主题")
        else:
            button.setText("关灯")
            button.setToolTip("切换到深色主题")

    def _current_theme_value(self) -> str:
        """返回当前主题对应要写入 JSON 的字符串值。"""
        try:
            return _THEME_ENUM_TO_VALUE.get(qconfig.themeMode.value, "auto")
        except Exception:
            return "auto"

    def _cap_field(self, widget: QWidget, width: int) -> QWidget:
        widget.setMaximumWidth(width)
        return widget

    def _init_ui(self):
        """启动第一段：外壳 + 翻译页。其余页面见 :data:`_STARTUP_STEPS`。

        左侧导航 + 右侧 stackedWidget 由 _init_shell() 先搭好，标题栏是系统的。
        翻译页自持控件，业务由 :class:`TranslationWorkspaceController` 承接；
        其余导航页仍各自 build(self)，控件属性挂载在 main_window 上。
        """
        from gui.pages.translation_workspace_page import TranslationWorkspacePage
        from gui.translation_workspace_controller import TranslationWorkspaceController

        # 翻译页：单文件工作台与多文件队列。
        self.workspace_page = TranslationWorkspacePage()
        self.workspace_page.build()
        self.translation_controller = TranslationWorkspaceController(self, self.workspace_page)
        self.translation_controller._wire_translation_page()
        self.addSubInterface(
            self.workspace_page,
            LineIcon.EDIT,
            "翻译",
            position=NavigationItemPosition.TOP,
        )
        self._style_page_background(self.workspace_page)

    def _style_page_background(self, page: QWidget) -> None:
        """给导航页启用 WA_StyledBackground，使 QSS 中的页面背景规则真的生效。

        不开这个属性，普通 QWidget 子类的 background-color 会被整条忽略。
        页面背景本身是 transparent，往下依次是 StackedWidget 的半透明表面、
        本窗口 paintEvent 画的不透明底——见 gui/fluent_theme.py「页面级背景」。
        """
        page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    def _build_whisper_transcribe_page(self) -> None:
        # 语音转字幕页：常驻以保留转录进程、目录监听与日志状态。
        # 子页留空，随后一页一步补（见 _STARTUP_STEPS）；信号接线不依赖子页控件，
        # 放这里就行，早接一步也不会漏掉补建期间冒出来的日志。
        self.whisper_transcribe_page = WhisperTranscribePage(defer_subpages=True)
        self.whisper_transcribe_page.log_signal.connect(self._log)
        self.whisper_transcribe_page.transcribe_finished.connect(
            self.translation_controller._on_whisper_transcribe_file_finished
        )
        self.whisper_transcribe_page.batch_finished.connect(
            self.translation_controller._on_whisper_transcribe_batch_finished
        )
        self.whisper_transcribe_page.producer_closed.connect(
            self.translation_controller._on_whisper_transcribe_producer_closed
        )
        self.whisper_transcribe_page.metadata_discovered.connect(
            self._on_video_metadata_discovered
        )
        subtitle_source_discovered = getattr(
            self.whisper_transcribe_page, "subtitle_source_discovered", None
        )
        if subtitle_source_discovered is not None:
            subtitle_source_discovered.connect(self._on_video_subtitle_discovered)

    def _build_whisper_step(self, step: str) -> None:
        self.whisper_transcribe_page.build_step(step)

    def _finish_whisper_transcribe_page(self) -> None:
        # 页面整体建好之后才挂进导航：和同步路径一样，导航项一出现内容就是全的。
        self.whisper_transcribe_page.finish_build()
        self.whisper_transcribe_page.set_preview_provider(
            self._speech_preview_snapshot
        )
        self.whisper_transcribe_page.speech_backend_settings.set_components_page_callback(
            self._open_speech_components_page
        )
        self.addSubInterface(
            self.whisper_transcribe_page,
            LineIcon.MICROPHONE,
            "语音转字幕",
            position=NavigationItemPosition.TOP,
        )
        self._style_page_background(self.whisper_transcribe_page)

    @staticmethod
    def _speech_time_seconds(value: str) -> float:
        match = re.fullmatch(r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})", str(value).strip())
        if match is None:
            raise ValueError(f"字幕时间格式无效：{value!r}")
        hours, minutes, seconds, millis = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis.ljust(3, "0")) / 1000

    def _speech_preview_snapshot(self) -> dict[str, Any]:
        """Freeze visible in-memory original text, including current row edits."""

        document = getattr(self.translation_controller, "_document", None)
        if document is None:
            raise ValueError("当前没有打开字幕预览")
        cues = tuple(
            SourceCue(
                str(subtitle.id),
                str(subtitle.text),
                self._speech_time_seconds(subtitle.start),
                self._speech_time_seconds(subtitle.end),
            )
            for subtitle in document.subtitles
        )
        if not cues:
            raise ValueError("当前预览没有字幕原文")
        active_path = (
            getattr(getattr(self.translation_controller, "_document_manager", None), "active_path", "")
            or document.path
        )
        return {
            "text": "\n".join(cue.text for cue in cues),
            "source_cues": cues,
            "text_path": str(active_path or ""),
        }

    def _open_bili_template_settings(self) -> None:
        settings_page = getattr(self, "settings_page", None)
        if settings_page is None or settings_page.findChild(QWidget, "bili-templates") is None:
            return
        self.switchTo(settings_page)
        settings_page.show_route("bili-templates")

    def _open_speech_components_page(self) -> None:
        settings_page = getattr(self, "settings_page", None)
        if settings_page is None or not hasattr(settings_page, "components_page"):
            return
        self.switchTo(settings_page)
        settings_page.show_route("components")

    def _build_online_video_page(self) -> None:
        # 构造签名要 whisper 页实例，所以这一步必须排在它后面。
        self.online_video_page = OnlineVideoPage(self.whisper_transcribe_page)
        self.online_video_page.metadata_discovered.connect(
            self._on_video_metadata_discovered
        )
        subtitle_source_discovered = getattr(
            self.online_video_page, "subtitle_source_discovered", None
        )
        if subtitle_source_discovered is not None:
            subtitle_source_discovered.connect(self._on_video_subtitle_discovered)
        self.online_video_page.request_whisper_page.connect(
            lambda: self.switchTo(self.whisper_transcribe_page)
        )
        # 在线字幕跳过了转录，所以它的落点是翻译页而不是语音转字幕页；
        # 导入排在切页之前，页面切过去时队列里已经有这份字幕。
        self.online_video_page.subtitle_ready.connect(self.translation_controller._on_online_subtitle_ready)
        self.online_video_page.request_translation_page.connect(
            lambda: self.switchTo(self.workspace_page)
        )
        self.addSubInterface(
            self.online_video_page,
            LineIcon.FILM,
            "在线视频",
            position=NavigationItemPosition.TOP,
        )
        self._style_page_background(self.online_video_page)

    def _build_bili_upload_page(self) -> None:
        # The unified page follows both metadata sources, while settings stays
        # pinned to the bottom section. The relay also buffers discoveries that
        # arrive between deferred startup steps.
        stored = self._settings_store.load().get("bili_upload", {})
        settings = load_upload_settings(stored if isinstance(stored, dict) else {})
        self.bili_upload_page = BiliUploadPage(
            settings,
            api_config=self.api_config,
        )
        self.bili_upload_page.set_language_provider(
            lambda: (
                getattr(
                    getattr(self, "source_lang_combo", None),
                    "currentText",
                    lambda: "",
                )(),
                getattr(
                    getattr(self, "target_lang_combo", None),
                    "currentText",
                    lambda: "",
                )(),
            )
        )
        self.bili_upload_page.set_knowledge_options_provider(
            self._bili_recommendation_knowledge_options
        )
        self.bili_upload_page.translate_title_requested.connect(
            self._translate_video_title
        )
        self.bili_upload_page.title_request_cancelled.connect(
            self._cancel_video_title_request
        )
        self.bili_upload_page.missing_titles_detected.connect(
            self._translate_missing_video_titles
        )
        self.bili_upload_page.template_settings_requested.connect(
            self._open_bili_template_settings
        )
        self.addSubInterface(
            self.bili_upload_page,
            LineIcon.SEND,
            "视频投稿",
            position=NavigationItemPosition.TOP,
        )
        self._style_page_background(self.bili_upload_page)

    def _on_video_metadata_discovered(self, metadata) -> None:
        submission_page = getattr(self, "bili_upload_page", None)
        if submission_page is None:
            self._pending_video_metadata.append(metadata)
            return
        submission_page.record_metadata(metadata)

    def _on_video_subtitle_discovered(
        self, subtitle_path: str, media_path: str, source_url: str
    ) -> None:
        submission_page = getattr(self, "bili_upload_page", None)
        link = (subtitle_path, media_path, source_url)
        if submission_page is None:
            self._pending_video_subtitle_links.append(link)
            return
        submission_page.session.register_source_subtitle(
            subtitle_path,
            media_path=media_path,
            source_url=source_url,
        )

    def _build_settings_page(self) -> None:
        # 设置页：模型与接口 / 翻译 / 术语与检查 / 译文处理 / 队列与导出 / 外观。
        # 原来的「翻译设置」「输出设置」两页、一个 API 模态对话框，以及原先平级的
        # 「术语管理」导航页都合并到这里。
        # 这一步只搭分栏骨架，各个分栏由 SETTINGS_BUILD_STEPS 逐个补。
        self.settings_page = SettingsPage()
        self.settings_page.build_shell()

    def _build_settings_step(self, step: str) -> None:
        self.settings_page.build_step(self, step)

    def _finish_settings_page(self) -> None:
        # 接线并落到默认分栏。挂进导航单独一步：这里已经要把「模型与接口」整栏
        # 显示出来，两件事合一步就是补建里最长的那一下。
        self.settings_page.finish_build()

    def _register_settings_page(self) -> None:
        self.addSubInterface(
            self.settings_page,
            LineIcon.SETTINGS,
            "设置",
            position=NavigationItemPosition.BOTTOM,
        )
        self._style_page_background(self.settings_page)

        # 主题按钮是直接操作，放入左栏底部但不注册为导航项。
        # 排在设置页之后：它和「设置」导航项共用 bottomLayout，顺序反了按钮就跑到上面。
        self.theme_toggle_button = PushButton()
        self.theme_toggle_button.setObjectName("swissThemeToggleButton")
        self.theme_toggle_button.setFixedWidth(158)
        self.theme_toggle_button.clicked.connect(self._toggle_theme)
        self.navigationInterface.bottomLayout.addWidget(
            self.theme_toggle_button,
            0,
            Qt.AlignBottom | Qt.AlignHCenter,
        )

    def _finish_startup(self) -> None:
        """收尾，并且**无论如何**把补建期间冻结的工作区解冻。

        收尾这一段读的是设置页/术语页/视频投稿页的控件：前面任何一步没建成，这里
        就会在半路抛出去。解冻曾经写在这一段的最后一行，于是一处失败 = 整个工作区
        永久禁用，用户连翻译都点不了，还没有任何解释（N-11）。
        现在解冻是结构性的 `finally`，它不读任何可选控件；这一段自己成不成功只决定
        「是否降级」和 `_startup_complete`。
        """
        try:
            self._wire_up_finished_startup()
            self._queue_component_update_auto_check()
            self._schedule_api_connection_check()
        except Exception:
            # A failed restoration must still release the hidden preparation
            # gate so the existing degraded-mode explanation can be displayed.
            self.translation_controller._workspace_restoring = False
            self._startup_complete = False
            raise
        finally:
            self._release_startup_freeze()

    def _release_startup_freeze(self) -> None:
        """解冻工作区并交代降级状态。只碰第一段就一定存在的东西。"""
        if self._startup_deferred:
            workspace = getattr(self, "workspace_page", None)
            if workspace is not None and not sip.isdeleted(workspace):
                workspace.setEnabled(True)
        self._startup_build_settled = True
        # Let _advance_startup_step record any final-step exception first.
        QTimer.singleShot(0, self._maybe_finish_startup_preparation)
        performance_trace.mark("startup.workspace_ready")
        if not self._startup_failures and self._startup_complete:
            if self._startup_deferred:
                logger.info("启动第二段完成：全部页面已就位")
            return
        steps = "、".join(step for step, _ in self._startup_failures) or "启动收尾"
        logger.error("启动未全部完成，界面处于降级状态：%s", steps)
        # 缺页要说出来。沉默的半成品界面比缺一页更糟：用户会以为是自己点错了。
        self._log(
            f"部分界面初始化失败（{steps}），相关功能本次不可用，其余功能可正常使用；"
            "设置本次不会被写回，以免覆盖你存过的配置。详情见日志文件。"
        )

    def _wire_up_finished_startup(self) -> None:
        """日志接管、跨页接线、设置回填、窗口状态。"""
        handler = logging_setup.attach_gui_handler(self._emit_log_message)
        self._gui_log_handler = handler
        # 正常退出走 closeEvent 摘处理器；没走到那一步就被销毁时（测试里建了不关的
        # 窗口、异常路径）也得摘干净，否则死处理器会一直挂在 root logger 上。
        # 回调里只碰 handler，绝不能引用 self——它就是为「self 已经没了」准备的。
        self.destroyed.connect(lambda *_: logging_setup.detach_handler(handler))
        self._connect_next_run_setting_notices()

        self.chk_use_proper_nouns.toggled.connect(self._on_use_proper_nouns_toggled)
        self._sync_glossary_ui()
        self._sync_proper_noun_ui()
        self._load_ui_settings()
        # 延迟启动已经在显示窗口之前摆好了几何（见 `_begin_deferred_startup`）。
        # 这里不能再摆一次：用户在补建的那两秒里拖动过窗口的话，会被拽回旧位置。
        if not self._startup_deferred:
            self._restore_window_state()
        self._update_theme_toggle_button()
        self.translation_controller._render_translation_capabilities()

        # 主题切换后刷新表格行内色与 danger 按钮文字色
        try:
            theme_change_notifier().theme_changed.connect(self._on_theme_changed)
        except Exception:
            pass

        # 窗口底那层不透明色是自己画的（见 paintEvent），主题一变就得重画。挂
        # themeChanged 而不是 themeChangedFinished：后者排在控件 repolish 与整表
        # 换色之后，底色会比控件晚几十毫秒才翻过去，看着就是「控件先变、底后变」。
        try:
            qconfig.themeChanged.connect(self._on_window_background_changed)
        except Exception:
            pass

        # 标准 Windows 标题栏的深浅跟随应用主题（DWM 属性，非客户区）。
        # install_native_title_bar_sync 内部已挂 theme_changed，切换时自动重刷。
        self._install_native_title_bar_sync()

        # 兜底：Win32 层的 EnableWindow 一旦泄漏，主窗口会丢弃所有鼠标消息，而
        # Qt 侧毫无察觉——弹出来的 mask 对话框也一起点不动。自愈并留下现场。
        install_window_input_watchdog(self, log=self._on_input_watchdog_healed)

        # 补建期间冻结的翻译页由 `_release_startup_freeze` 解冻——它在 `finally`
        # 里，这一段哪一行抛出去都跑得到（见 `_finish_startup`）。

        # 放在最后一行：`_load_ui_settings` 已经把存储里的值回填到控件上了，
        # 从这一刻起 `_save_ui_settings` 写回去的才是用户自己的配置。
        # 有步骤没做成时它保持 False：那时控件上是构造默认值，写回去等于把用户
        # 的整份配置静默重置（见 `_save_ui_settings`）。
        self._startup_complete = not self._startup_failures
        self.translation_controller._restore_translation_workspace()

    def _queue_component_update_auto_check(self) -> None:
        """Queue component network checks after startup settings have been restored."""

        if not self._startup_complete or self._startup_aborted:
            return

        def schedule() -> None:
            if (
                sip.isdeleted(self)
                or not self._startup_complete
                or self._startup_aborted
            ):
                return
            settings_page = getattr(self, "settings_page", None)
            components_page = getattr(settings_page, "components_page", None)
            if components_page is None or sip.isdeleted(components_page):
                return
            scheduler = getattr(components_page, "maybe_schedule_auto_check", None)
            if callable(scheduler):
                scheduler()

        QTimer.singleShot(0, schedule)

    def _connect_next_run_setting_notices(self) -> None:
        """"仅下次任务生效"的设置改动时给用户一句明确交代。

        这些设置照常保存，但活动任务用的是启动时冻结的快照；不说清楚，用户
        会以为改动立刻作用到了正在跑的这一批。
        """
        notices = (
            (self.batch_mode_combo.currentIndexChanged, "分批模式"),
            (self.batch_limit_spin.valueChanged, "分批大小"),
            (self.context_size_spin.valueChanged, "上下文条数"),
            (self.context_revision_combo.currentIndexChanged, "上下文修订策略"),
            (self.source_lang_combo.currentTextChanged, "源语言"),
            (self.target_lang_combo.currentTextChanged, "目标语言"),
            (self.batch_thread_spin.valueChanged, "并发数"),
            (self.chk_force_json.toggled, "JSON 模式"),
            (self.chk_auto_retry.toggled, "自动重试"),
            (self.chk_use_glossary.toggled, "字段替换启用状态"),
            (self.chk_use_proper_nouns.toggled, "专有名词启用状态"),
            (self.chk_glossary_force_all.toggled, "术语注入策略"),
            (self.glossary_similarity_spin.valueChanged, "字段替换匹配相似度"),
            (self.glossary_min_chars_spin.valueChanged, "字段替换最小匹配字数"),
            (self.chk_proper_noun_force_all.toggled, "专有名词注入策略"),
            (self.proper_noun_similarity_spin.valueChanged, "专有名词匹配相似度"),
            (self.proper_noun_min_chars_spin.valueChanged, "专有名词最小匹配字数"),
            (self.chk_remove_terminal_period.toggled, "句末标点策略"),
            (self.chk_low_cost_mode.toggled, "低成本模式"),
            (self.chk_auto_export.toggled, "自动导出设置"),
            (self.chk_pack_export.toggled, "打包导出设置"),
            (self.chk_translate_filename.toggled, "文件名翻译设置"),
        )
        for signal, label in notices:
            signal.connect(
                lambda *_args, name=label: self._notify_if_run_active(name)
            )

    def _notify_if_run_active(self, what: str) -> None:
        if self.translation_controller._run_snapshot is None:
            return
        self.translation_controller._notify_settings_apply_next_run(what)

    def _make_editable_combo(self, items: list[str] | None = None) -> EditableComboBox:
        combo = EditableComboBox(self)
        if items:
            combo.addItems(items)
        return combo

    def _get_backup_status_text(self) -> str:
        if self.api_config.backup_enabled:
            return "已启用"
        return "未启用"

    def _sync_glossary_ui(self):
        """Refresh the glossary widgets without stomping the user's choice.

        The checkbox is a persisted setting; deriving it from the rule count
        used to silently re-enable the glossary on every restart.
        """
        count = len(self.glossary.rules)
        self.glossary_count_label.setText(f"规则: {count}")
        self.chk_use_glossary.setEnabled(count > 0)
        if count == 0:
            # Nothing to apply: unchecking here is a display state, and the
            # persisted preference is restored as soon as rules come back.
            self.chk_use_glossary.setChecked(False)
        elif not self.chk_use_glossary.isChecked() and self._use_glossary_preference:
            self.chk_use_glossary.setChecked(True)

    def _on_use_glossary_toggled(self, checked: bool) -> None:
        if self.chk_use_glossary.isEnabled():
            self._use_glossary_preference = bool(checked)

    def _on_use_proper_nouns_toggled(self, checked: bool) -> None:
        if self.chk_use_proper_nouns.isEnabled():
            self._use_proper_noun_preference = bool(checked)

    # ------------------------------------------------------------ 拼写词典

    def _spell_dictionary_ids(self) -> tuple:
        """当前生效的词典组合，按设置页复选框的排列顺序。

        没有复选框（镜像目录为空）时回落到上一次存下的偏好，让"这台机器暂时
        没放词典"不至于把用户的选择改写掉。
        """
        boxes = getattr(self, "spell_dictionary_checks", None)
        if not boxes:
            return tuple(self._spell_dictionary_preference) or DEFAULT_DICTIONARY_IDS
        checked = tuple(name for name, box in boxes.items() if box.isChecked())
        return checked or DEFAULT_DICTIONARY_IDS

    def _on_spell_dictionary_toggled(self, dictionary_id: str, checked: bool) -> None:
        """守住「至少一套」，并把结果记进偏好。

        零词典不是一个有意义的配置，它等于悄悄关掉拼写检查——检查照跑，
        却一个拼写错误都报不出来，用户只会以为字幕很干净。
        """
        boxes = getattr(self, "spell_dictionary_checks", None)
        if not boxes:
            return
        if not checked and not any(box.isChecked() for box in boxes.values()):
            fallback = DEFAULT_DICTIONARY_ID if DEFAULT_DICTIONARY_ID in boxes else next(iter(boxes))
            box = boxes[fallback]
            box.blockSignals(True)
            box.setChecked(True)
            box.blockSignals(False)
            InfoBar.info(
                title="至少要启用一套词典",
                content=f"已重新启用 {fallback}；一套都不开等于关掉拼写检查。",
                parent=self,
                duration=4000,
            )
        self._spell_dictionary_preference = list(self._spell_dictionary_ids())

    def _apply_spell_dictionary_ids(self, values) -> None:
        """把存下来的组合还原到复选框上。

        存过的 id 在这台机器上不存在时不做任何补救：词典镜像是人工准备的，
        少了哪一套是用户自己的目录状态，程序默默换一套只会让结论对不上。
        """
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            return
        wanted = [str(value).strip() for value in values if str(value).strip()]
        self._spell_dictionary_preference = list(wanted) or list(DEFAULT_DICTIONARY_IDS)
        boxes = getattr(self, "spell_dictionary_checks", None)
        if not boxes:
            return
        lowered = {value.lower() for value in wanted}
        for name, box in boxes.items():
            box.blockSignals(True)
            box.setChecked(name.lower() in lowered)
            box.blockSignals(False)
        if not any(box.isChecked() for box in boxes.values()):
            fallback = DEFAULT_DICTIONARY_ID if DEFAULT_DICTIONARY_ID in boxes else next(iter(boxes))
            boxes[fallback].blockSignals(True)
            boxes[fallback].setChecked(True)
            boxes[fallback].blockSignals(False)
        self._spell_dictionary_preference = list(self._spell_dictionary_ids())

    @performance_trace.traced("main_window.load_ui_settings")
    def _load_ui_settings(self):
        data = self._settings_store.load()
        blocked = self.reduce_motion_switch.blockSignals(True)
        self.reduce_motion_switch.setChecked(data.get("reduce_motion", False))
        self.reduce_motion_switch.blockSignals(blocked)
        set_disclosure_motion(self, not self.reduce_motion_switch.isChecked())
        self.stackedWidget.setAnimationEnabled(not self.reduce_motion_switch.isChecked())
        self.workspace_page.set_task_animation_enabled(not self.reduce_motion_switch.isChecked())
        self._background_opacity = data.get("window_background_opacity", 50)
        self._sync_background_opacity_controls()
        self._surface_opacity = data.get("window_surface_opacity", 70)
        self._sync_surface_opacity_controls()
        self._control_opacity = data.get("window_control_opacity", 70)
        self._sync_control_opacity_controls()
        self._background_blur_radius = data.get("window_background_blur_radius", 24)
        blocked = self.window_background_blur_spin.blockSignals(True)
        self.window_background_blur_spin.setValue(self._background_blur_radius)
        self.window_background_blur_spin.blockSignals(blocked)
        self._popup_blur_radius = data.get("window_popup_blur_radius", 24)
        self._popup_opacity = data.get("window_popup_opacity", 85)
        for control, value in ((self.window_popup_blur_spin, self._popup_blur_radius),
                               (self.window_popup_opacity_spin, self._popup_opacity)):
            blocked = control.blockSignals(True)
            control.setValue(value)
            control.blockSignals(blocked)
        self._background_enabled = data.get("window_background_enabled", True)
        self._backdrop_controller.set_requested_enabled(self._background_enabled)
        image_path = data.get("window_background_image_path", "")
        if image_path != self._background_image.path:
            self._load_background_image(image_path)
        else:
            # The initial image and fill preferences were already applied
            # before building children; explicit Reload still decodes anew.
            self._refresh_background()
        self._sync_window_transparency_status()
        set_fluent_accent_color(data.get("accent_color", DEFAULT_ACCENT_COLOR))
        self._sync_accent_color_picker()
        blocked = self.font_bold_switch.blockSignals(True)
        self.font_bold_switch.setChecked(data.get("font_bold", False))
        self.font_bold_switch.blockSignals(blocked)
        if font_bold_enabled() != self.font_bold_switch.isChecked():
            set_font_bold(QApplication.instance(), self.font_bold_switch.isChecked())
        self.chk_translation_resume_enabled.setChecked(bool(data.get("translation_resume_enabled", True)))
        requested_preset_id = str(
            data.get("current_term_preset_id", DEFAULT_PRESET_ID)
        )
        preset_id_to_load = requested_preset_id
        if requested_preset_id != DEFAULT_PRESET_ID and not any(
            preset.id == requested_preset_id for preset in self._term_preset_catalog.list()
        ):
            preset_id_to_load = DEFAULT_PRESET_ID
            logger.warning(
                "[terms:preset] 已保存的术语预设不存在，将恢复默认预设 | id=%s",
                requested_preset_id,
            )
        if not self._activate_term_preset(
            preset_id_to_load, persist=False, show_error=False
        ):
            self._activate_term_preset(
                DEFAULT_PRESET_ID, persist=False, show_error=False
            )
        if requested_preset_id != self._current_term_preset_id:
            data["current_term_preset_id"] = self._current_term_preset_id
            self._settings_store.save(data)
        if "source_lang" in data:
            self.source_lang_combo.setText(data["source_lang"])
        if "target_lang" in data:
            self.target_lang_combo.setText(data["target_lang"])
        if "batch_mode_index" in data:
            self.batch_mode_combo.blockSignals(True)
            self.batch_mode_combo.setCurrentIndex(data["batch_mode_index"])
            self.batch_mode_combo.blockSignals(False)
        if "batch_limit" in data:
            self.batch_limit_spin.setValue(data["batch_limit"])
        if "batch_thread_count" in data:
            self.batch_thread_spin.setValue(data["batch_thread_count"])
        if "context_size" in data:
            self.context_size_spin.setValue(data["context_size"])
        self.chk_skip_duplicate_subtitles.setChecked(
            bool(data.get("skip_duplicate_subtitles", True))
        )
        try:
            duplicate_threshold = int(data.get("duplicate_subtitle_threshold", 10))
        except (TypeError, ValueError, OverflowError):
            duplicate_threshold = 10
        self.duplicate_subtitle_threshold_spin.setValue(
            min(1000, max(1, duplicate_threshold))
        )
        if "force_json" in data:
            self.chk_force_json.setChecked(data["force_json"])
        if "auto_retry" in data:
            self.chk_auto_retry.setChecked(data["auto_retry"])
        if "translate_filename" in data:
            self.chk_translate_filename.setChecked(data["translate_filename"])
        if "remove_terminal_period" in data:
            value = data["remove_terminal_period"]
            self.chk_remove_terminal_period.setChecked(
                value if isinstance(value, bool) else True
            )
        if "low_cost_mode" in data:
            value = data["low_cost_mode"]
            self.chk_low_cost_mode.setChecked(
                value if isinstance(value, bool) else True
            )
        if "target_visual_chars" in data:
            self.target_chars_spin.setValue(data["target_visual_chars"])
        if "hard_max_visual_chars" in data:
            self.hard_max_chars_spin.setValue(data["hard_max_visual_chars"])
        if "glossary_mode" in data:
            mode = migrate_glossary_mode(data["glossary_mode"])
            if mode == GLOSSARY_MODE_PROMPT_ONLY:
                self.radio_prompt_only.setChecked(True)
            elif mode == GLOSSARY_MODE_REPLACE_ONLY:
                self.radio_replace_only.setChecked(True)
            else:
                self.radio_pre_prompt_post.setChecked(True)
        self.chk_glossary_force_all.setChecked(
            bool(data.get("glossary_prompt_force_all", False))
        )
        self.glossary_similarity_spin.setValue(
            int(round(float(data.get("glossary_prompt_similarity", 0.50)) * 100))
        )
        self.glossary_min_chars_spin.setValue(
            int(data.get("glossary_prompt_min_matching_chars", 5))
        )
        self._on_glossary_force_all_toggled(self.chk_glossary_force_all.isChecked())
        self.chk_proper_noun_force_all.setChecked(
            bool(data.get("proper_noun_prompt_force_all", False))
        )
        self.proper_noun_similarity_spin.setValue(
            int(round(float(data.get("proper_noun_prompt_similarity", 0.50)) * 100))
        )
        self.proper_noun_min_chars_spin.setValue(
            int(data.get("proper_noun_prompt_min_matching_chars", 5))
        )
        self._on_proper_noun_force_all_toggled(
            self.chk_proper_noun_force_all.isChecked()
        )
        if "preserve_model_linebreaks" in data:
            if data["preserve_model_linebreaks"]:
                self.radio_keep_wrap.setChecked(True)
            else:
                self.radio_sys_wrap.setChecked(True)
        if "context_revision" in data:
            idx = self.context_revision_combo.findData(data["context_revision"])
            if idx >= 0:
                self.context_revision_combo.setCurrentIndex(idx)
        if "resume_config_change" in data:
            idx = self.resume_config_change_combo.findData(data["resume_config_change"])
            if idx >= 0:
                self.resume_config_change_combo.setCurrentIndex(idx)
        if "use_glossary" in data:
            self._use_glossary_preference = bool(data["use_glossary"])
            self.chk_use_glossary.setChecked(
                self._use_glossary_preference and self.chk_use_glossary.isEnabled()
            )
        if "use_proper_nouns" in data:
            self._use_proper_noun_preference = bool(data["use_proper_nouns"])
            self.chk_use_proper_nouns.setChecked(
                self._use_proper_noun_preference
                and self.chk_use_proper_nouns.isEnabled()
            )
        if "spell_dictionary_ids" in data:
            self._apply_spell_dictionary_ids(data["spell_dictionary_ids"])
        if "batch_output_dir" in data:
            self.batch_output_edit.setText(data["batch_output_dir"])
        if "batch_auto_export" in data:
            self.chk_auto_export.setChecked(data["batch_auto_export"])
        if "batch_pack_export" in data:
            self.chk_pack_export.setChecked(data["batch_pack_export"])
        if "preview_visible_lines" in data:
            index = self.preview_density_combo.findData(data["preview_visible_lines"])
            if index >= 0:
                self.preview_density_combo.setCurrentIndex(index)
        if "preview_font_size" in data:
            self.preview_font_spin.setValue(data["preview_font_size"])
        recommendation_data = data.get("bili_recommendations")
        if isinstance(recommendation_data, dict):
            self.chk_bili_auto_category_recommendation.setChecked(
                bool(recommendation_data.get("auto_category", True))
            )
            self.chk_bili_auto_tag_recommendation.setChecked(
                bool(recommendation_data.get("auto_tags", True))
            )
            compact_prompt = recommendation_data.get("compact_prompt", True)
            self.chk_bili_compact_recommendation_prompt.setChecked(
                compact_prompt if isinstance(compact_prompt, bool) else True
            )
        self._on_bili_recommendation_settings_changed()
        self._apply_preview_appearance()
        self._sync_theme_combo()
        self.whisper_transcribe_page.apply_settings(data["whisper_transcribe"])
        self.whisper_transcribe_page.apply_speech_settings(data.get("speech_backends", {}))
        video_form_data = data.get("video_form")
        if isinstance(video_form_data, dict):
            self.bili_upload_page.apply_video_form_settings(video_form_data)
        settings_page = getattr(self, "settings_page", None)
        components_page = getattr(settings_page, "components_page", None)
        apply_component_update_settings = getattr(
            components_page, "apply_component_update_settings", None
        )
        component_updates = data.get("component_updates")
        if callable(apply_component_update_settings) and isinstance(
            component_updates, dict
        ):
            apply_component_update_settings(component_updates)

    def _on_component_update_settings_changed(self, section: dict) -> None:
        """Persist a complete component-update section through UserSettingsStore."""

        if not self._startup_complete or self._startup_aborted:
            return
        self._settings_store.update_section("component_updates", section)

    def _save_ui_settings(self):
        """把设置页/术语页/子页控件上的当前取值整体写回存储。

        启动第二段没跑完就整段跳过，一个字都不写。这不是「少存一次」的取舍：
        这一整段读的全是设置页、术语页、语音转字幕页和视频投稿页的控件（见
        `gui/pages/settings_page.py` 等的 `main_window.xxx = ...`），而它们的
        取值要到 `_finish_startup` 里的 `_load_ui_settings` 才被回填成用户存过
        的值。在那之前控件要么还不存在，要么拿的是构造默认值——此时保存等于把
        用户的整份配置静默重置成默认，比缺一次保存严重得多。
        窗口几何、API 配置和术语数据不经过这里（见 `closeEvent`），它们照常保存。
        """
        if not self._startup_complete:
            logger.info("启动第二段未完成即关闭，跳过界面设置保存以免覆盖用户配置")
            return
        data = self._settings_store.load()
        data.update({
            "translation_resume_enabled": self.chk_translation_resume_enabled.isChecked(),
            "source_lang": self.source_lang_combo.currentText(),
            "target_lang": self.target_lang_combo.currentText(),
            "batch_mode_index": self.batch_mode_combo.currentIndex(),
            "batch_limit": self.batch_limit_spin.value(),
            "batch_thread_count": self.batch_thread_spin.value(),
            "context_size": self.context_size_spin.value(),
            "skip_duplicate_subtitles": self.chk_skip_duplicate_subtitles.isChecked(),
            "duplicate_subtitle_threshold": self.duplicate_subtitle_threshold_spin.value(),
            "force_json": self.chk_force_json.isChecked(),
            "auto_retry": self.chk_auto_retry.isChecked(),
            "translate_filename": self.chk_translate_filename.isChecked(),
            "remove_terminal_period": self.chk_remove_terminal_period.isChecked(),
            "low_cost_mode": self.chk_low_cost_mode.isChecked(),
            "target_visual_chars": self.target_chars_spin.value(),
            "hard_max_visual_chars": self.hard_max_chars_spin.value(),
            "glossary_mode": self._get_glossary_mode(),
            "glossary_prompt_force_all": self.chk_glossary_force_all.isChecked(),
            "glossary_prompt_similarity": self.glossary_similarity_spin.value() / 100.0,
            "glossary_prompt_min_matching_chars": self.glossary_min_chars_spin.value(),
            "proper_noun_prompt_force_all": self.chk_proper_noun_force_all.isChecked(),
            "proper_noun_prompt_similarity": self.proper_noun_similarity_spin.value() / 100.0,
            "proper_noun_prompt_min_matching_chars": self.proper_noun_min_chars_spin.value(),
            "preserve_model_linebreaks": self.radio_keep_wrap.isChecked(),
            "context_revision": self.context_revision_combo.currentData(),
            "resume_config_change": self.resume_config_change_combo.currentData(),
            # 保存用户意愿本身，而不是「当前是否有规则」的派生状态。
            "use_glossary": (
                self.chk_use_glossary.isChecked()
                if self.chk_use_glossary.isEnabled()
                else self._use_glossary_preference
            ),
            "use_proper_nouns": (
                self.chk_use_proper_nouns.isChecked()
                if self.chk_use_proper_nouns.isEnabled()
                else self._use_proper_noun_preference
            ),
            "current_term_preset_id": self._current_term_preset_id,
            "spell_dictionary_ids": list(self._spell_dictionary_ids()),
            "batch_output_dir": self.batch_output_edit.text(),
            "batch_auto_export": self.chk_auto_export.isChecked(),
            "batch_pack_export": self.chk_pack_export.isChecked(),
            "preview_visible_lines": self.preview_density_combo.currentData(),
            "preview_font_size": self.preview_font_spin.value(),
            "theme": self._current_theme_value(),
            "accent_color": get_accent_color(),
            "font_bold": self.font_bold_switch.isChecked(),
            "reduce_motion": self.reduce_motion_switch.isChecked(),
            "window_background_enabled": self._background_enabled,
            "window_background_opacity": self._background_opacity,
            "window_surface_opacity": self._surface_opacity,
            "window_control_opacity": self._control_opacity,
            "window_background_blur_radius": self._background_blur_radius,
            "window_popup_blur_radius": self._popup_blur_radius,
            "window_popup_opacity": self._popup_opacity,
            "window_background_image_path": self._background_image.path,
        })
        existing = data.get("whisper_transcribe", {})
        if not isinstance(existing, dict):
            existing = {}
        whisper_settings = {
            **existing,
            **self.whisper_transcribe_page.serialize_settings(),
        }
        data["whisper_transcribe"] = whisper_settings
        data["speech_backends"] = self.whisper_transcribe_page.serialize_speech_settings()
        data["video_form"] = self.bili_upload_page.serialize_video_form_settings()
        data["bili_upload"] = self.bili_upload_page.serialize_settings()
        data["bili_recommendations"] = {
            **data.get("bili_recommendations", {}),
            "auto_category": self.chk_bili_auto_category_recommendation.isChecked(),
            "auto_tags": self.chk_bili_auto_tag_recommendation.isChecked(),
            "compact_prompt": self.chk_bili_compact_recommendation_prompt.isChecked(),
        }
        self._settings_store.save(data)

    def _restore_window_state(self, *, show_maximized: bool = True):
        """从注册表读回上次退出时的位置/尺寸/最大化状态。

        `move()` 对顶层窗口设的是 **frame** 左上角，所以注册表里的 `pos` 也按
        frame 坐标存（换算在 `_save_window_state` 一侧，见 `_frame_offset`）。
        无边框时代夹在中间的那道「夹进可用区」已随夹取链路一并删除——它是为了
        兜住自研边框层漂出屏幕的故障，标准标题栏由系统管边框，不会有那种漂移；
        窗口真的开在拔掉的显示器上时，Windows 自己会把它拉回主屏。
        """
        settings = QSettings(*self._window_settings_identity)
        pos = settings.value("pos", defaultValue=None)
        size = settings.value("size", defaultValue=None)
        screens = QGuiApplication.screens()
        geometry = QRect(pos, size) if isinstance(pos, QPoint) and isinstance(size, QSize) else QRect()
        valid_geometry = (
            geometry.isValid()
            and size.width() > 0
            and size.height() > 0
            and any(geometry.intersects(screen.availableGeometry()) for screen in screens)
            and (
                not screens
                or size.width() <= max(screen.availableGeometry().width() for screen in screens)
                and size.height() <= max(screen.availableGeometry().height() for screen in screens)
            )
        )
        if valid_geometry:
            self.resize(size)
            self.move(pos)
        elif pos is not None or size is not None:
            logger.warning("忽略损坏或已离屏的窗口几何: pos=%r size=%r", pos, size)
        maximized = settings.value("maximized", False)
        if maximized in (True, "true", "True", 1, "1"):
            if show_maximized:
                self.showMaximized()
            else:
                self.setWindowState(self.windowState() | Qt.WindowMaximized)

    def showEvent(self, event):
        super().showEvent(event)
        # 布局跑完一轮之后 minimumSizeHint 才是真的，所以记账排到下一轮事件循环。
        if not self._size_floor_logged:
            self._size_floor_logged = True
            QTimer.singleShot(0, self._log_minimum_size_floor)

    def _log_minimum_size_floor(self) -> None:
        """一次性记下窗口的真实下限，长期保留。

        真实下限是 `max(setMinimumSize, 布局 minimumSizeHint)`——布局那一半不受
        `_MIN_WINDOW_SIZE` 管，页面内容超标时它会顶着下限往上抬，改常量也不生效。
        回到 Qt 5.15 之后 dpr 通常是 1.0，这三个量与可用区摆在一起才看得出
        800x620 这个下限在当前机器上到底落成多大（迁移计划 v2.2 决策 4 的复核点）。
        成本是一行 DEBUG，所以不设开关。
        """
        if sip.isdeleted(self):
            return
        screen = self.screen() or QGuiApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else QRect()
        logger.debug(
            "Window size floor: effective=%s minimumSize=%s hint=%s available=%s",
            _size_tuple(self.minimumSizeHint().expandedTo(self.minimumSize())),
            _size_tuple(self.minimumSize()),
            _size_tuple(self.minimumSizeHint()),
            available.getRect(),
        )

    def _frame_offset(self) -> QPoint:
        """客户区左上角相对 frame 左上角的偏移（左边框宽，标题栏高 + 上边框）。

        存读两端量的不是同一个矩形：`move()` 设的是 frame 左上角，而
        `normalGeometry()` 返回的是**客户区**矩形。本机实测 `move(200, 200)`
        之后 `frameGeometry()` 是 (200, 200)，`normalGeometry()` 却是 (201, 230)。
        无边框时代两者恒等，所以「存客户区、读 frame」这个不对称一直看不出来；
        换回标准标题栏之后每存读一轮就多吃一条标题栏，窗口每次启动往下爬 30px
        （150% 缩放下的实测值），爬够十几次就掉出屏幕下沿。

        `frameMargins()` 在最大化状态下报的仍是还原态的边框厚度（实测两种状态
        都是 (1, 30, 1, 1)），所以最大化时存下的还原态几何也换算得对。
        """
        handle = self.windowHandle()
        if handle is None:
            # 还没有原生句柄（未 show，或 offscreen 平台）：根本没有边框，
            # 两套坐标本来就重合。
            return QPoint()
        margins = handle.frameMargins()
        return QPoint(margins.left(), margins.top())

    def _save_window_state(self):
        """存下还原态几何与最大化状态，与 `_restore_window_state` 对称。

        `pos` 换算成 frame 坐标再落盘，恢复侧的 `move()` 才接得住（见
        `_frame_offset`）。`size` 不用换：`normalGeometry().size()` 与
        `resize()` 量的都是客户区。

        注册表键是历史键（见 _QSETTINGS_ORG/_QSETTINGS_APP），PySide6 时代存下的
        pos/size/maximized 在这里读得回来，格式一个字都没变。
        无边框时代落盘前还夹一道可用区（防故障几何跨重启复发），随夹取链路一并删除。
        """
        settings = QSettings(*self._window_settings_identity)
        geometry = self.normalGeometry()
        settings.setValue("pos", geometry.topLeft() - self._frame_offset())
        settings.setValue("size", geometry.size())
        settings.setValue("maximized", self.isMaximized())

    def closeEvent(self, event):
        # A pending programmatic edit must be decided before any shutdown begins.
        if self.glossary.has_pending_changes:
            try:
                decision = approve_glossary(self.glossary.rules, "save", self.glossary.default_path, self)
                if decision is None:
                    event.ignore()
                    return
                commit_glossary(self.glossary, self.glossary.rules, decision)
            except Exception as exc:
                InfoBar.error(title="保存失败", content=str(exc), parent=self, duration=-1)
                event.ignore()
                return
        if not getattr(self, "_close_requested", False):
            self._close_requested = True
            self.translation_controller._translation_request_token += 1
            self._startup_was_incomplete_on_close = not self._startup_complete
            self._startup_aborted = True
            self._session_flush_complete = False
            self._session_flush_pending = False
            self._close_retry_timer = QTimer(self)
            self._close_retry_timer.setInterval(150)
            self._close_retry_timer.timeout.connect(self._retry_requested_close)
            self._close_retry_timer.start()
            controller = getattr(self.translation_controller, "_subtitle_video_link_controller", None)
            if controller:
                controller.begin_closing()
            notice = InfoBar.info(title="正在关闭", content="正在停止后台任务并保存本地工作。", parent=self, duration=-1)
            if notice is not None and hasattr(notice, "addWidget"):
                button = PushButton("返回程序", notice)
                button.clicked.connect(lambda: self._cancel_translation_closing(notice))
                notice.addWidget(button)
        if not getattr(self, "_close_state_saved", False):
            self._save_ui_settings()
            self._save_window_state()
            self.api_config.save(self._api_config_save_path)
            self.proper_noun_manager.auto_save()
            self._close_state_saved = True
        # 这个函数开头曾经是 `complete_startup()`：为了让下面的收尾拿到一个完整
        # 窗口，先把剩下的页面同步补完。代价是本机实测最多 2.9 秒的「点了关闭
        # 没反应」，而补出来的那些页面唯一的用途就是马上被销毁。
        # 现在改成中止补建（见下方 `_startup_aborted`），收尾自己承担「页面可能
        # 不存在」：没建过的页面没有线程、没有子进程，本来就没有东西要停。
        workers = self.translation_controller._translation_tasks.begin_closing()
        for worker in workers:
            request_stop = getattr(worker, "request_stop", None)
            if callable(request_stop):
                request_stop()

        active_translation = self.translation_controller._translation_tasks.active_task()
        if active_translation is not None:
            self.translation_controller._render_translation_capabilities()
            notice = InfoBar.warning(
                title="警告",
                content="翻译任务正在停止并清理，完成保存后将自动关闭程序。",
                parent=self,
                duration=5000,
            )
            if notice is not None and hasattr(notice, "addWidget"):
                return_button = PushButton("返回程序", notice)
                return_button.clicked.connect(
                    lambda: self._cancel_translation_closing(notice)
                )
                notice.addWidget(return_button)
            event.ignore()
            return

        # Test/plugin workers may predate the registry and be injected directly.
        # They still must not make close unsafe, but real entry points never use
        # this fallback.
        if self.translation_controller._worker and getattr(self.translation_controller._worker, "isRunning", lambda: False)():
            InfoBar.warning(
                title="警告",
                content="正在等待翻译线程退出，完成保存后将自动关闭程序。",
                parent=self,
                duration=5000,
            )
            event.ignore()
            return

        if self._check_worker and self._check_worker.isRunning():
            # 光提示"请稍后再关闭"会让用户干等：检查没有取消入口时唯一的出路
            # 就是杀进程。这里顺手请求取消，worker 在下一个 cue 边界就收尾。
            self._cancel_check()
            InfoBar.warning(
                title="警告",
                content="字幕检查正在停止，完成保存后将自动关闭程序。",
                parent=self,
                duration=5000,
            )
            event.ignore()
            return

        if self.translation_controller._batch_worker and getattr(self.translation_controller._batch_worker, "isRunning", lambda: False)():
            InfoBar.warning(
                title="警告",
                content="正在等待批量翻译结束，完成保存后将自动关闭程序。",
                parent=self,
                duration=5000,
            )
            event.ignore()
            return

        if self.translation_controller._retranslate_worker and self.translation_controller._retranslate_worker.isRunning():
            InfoBar.warning(
                title="警告",
                content="正在等待重新翻译结束，完成保存后将自动关闭程序。",
                parent=self,
                duration=5000,
            )
            event.ignore()
            return

        running_title_workers = [
            worker
            for worker in tuple(self._video_title_workers)
            if getattr(worker, "isRunning", lambda: False)()
        ]
        if running_title_workers:
            # 与上面 _check_worker 分支同一个理由：光提示「请稍候」会让用户干等一次
            # 完整的 LLM 往返，没有收手入口。它们都是 FilenameTranslateWorker，
            # 自带 request_stop，顺手请求即可——并发跑几条就全部请求一遍。
            for worker in running_title_workers:
                request_stop = getattr(worker, "request_stop", None)
                if callable(request_stop):
                    request_stop()
            InfoBar.warning(
                title="警告",
                content="视频标题正在停止翻译，请稍候。",
                parent=self,
                duration=5000,
            )
            event.ignore()
            return

        if any(worker.isRunning() for worker in self.translation_controller._batch_export_workers):
            InfoBar.warning(
                title="警告",
                content="正在等待导出完成，完成保存后将自动关闭程序。",
                parent=self,
                duration=5000,
            )
            event.ignore()
            return

        controller = getattr(self.translation_controller, "_subtitle_video_link_controller", None)
        if controller and not controller.shutdown():
            event.ignore()
            return
        if not getattr(self, "_session_flush_complete", False) and not getattr(self, "_explicit_unsaved_exit", False):
            event.ignore()
            if not self._session_flush_pending:
                self._flush_work_sessions_for_close()
            return

        # 补建中止时这些页可能根本没建过（见本函数开头）。没建过就没有后台线程、
        # 子进程或临时文件要收，跳过即可——`getattr` 缺席分支就是这个意思。
        # 关闭这些页面是「全有或全无」的：先逐个 shutdown()，只要有任意一页没能
        # 停下来，就把**这一轮里已经停好的那几页也一并撤回**。
        # 早先只撤回失败的那一页，于是先停好的页面会卡在半关闭的中间态：它的
        # `_shutdown_complete` 已经置位、队列已标记停摆、download_service 已关，
        # 而窗口还要继续用——这个页面此后彻底不接活，用户只能重启程序。
        page_shutdowns = (
            (
                getattr(self, "online_video_page", None),
                "在线视频任务仍在停止",
                "正在等待后台任务结束，完成保存后将自动关闭程序。",
            ),
            (
                getattr(self, "bili_upload_page", None),
                "B 站投稿任务仍在停止",
                "正在等待后台投稿任务结束，完成保存后将自动关闭程序。",
            ),
        )
        attempted_pages = []
        refusal = None
        for page, title, content in page_shutdowns:
            if page is None:
                continue
            attempted_pages.append(page)
            if not page.shutdown():
                refusal = (title, content)
                break
        if refusal is not None:
            # 撤回 shutdown() 置下的「已进入终态」，否则队列此后永远不接新任务
            # 关闭意图仍保持；自动请求只能在用户选择返回程序后恢复。
            for page in attempted_pages:
                self._cancel_page_shutdown(page)
            InfoBar.warning(
                title=refusal[0],
                content=refusal[1],
                parent=self,
                duration=5000,
            )
            event.ignore()
            return
        # 过了这一行就一定会 accept，补建可以掐断了。刻意压到最后一个可能
        # `event.ignore()` 的检查之后：上面任何一条「先别关」的分支返回后窗口都
        # 还要继续用，那时候停掉补建会留下一个永远建不完的半成品界面。
        # 上面那些检查之间不会转事件循环，所以晚置位一点也不会漏进任何一步。
        self._startup_aborted = True
        settings_page = getattr(self, "settings_page", None)
        components_page = getattr(settings_page, "components_page", None)
        shutdown_components = getattr(components_page, "shutdown", None)
        if callable(shutdown_components):
            shutdown_components()
        whisper_transcribe_page = getattr(self, "whisper_transcribe_page", None)
        if whisper_transcribe_page is not None:
            whisper_transcribe_page.shutdown()
        api_settings_form = getattr(self, "api_settings_form", None)
        if api_settings_form is not None:
            # 在途的「从服务器拉取」是一个挂在控件树上的 QThread，控件树析构时它
            # 还在跑就会 qFatal，把下面这些收尾全部跳过。
            api_settings_form.shutdown()

        logging_setup.detach_handler(self._gui_log_handler)
        self._gui_log_handler = None
        manager = getattr(self.translation_controller, "_translation_session_manager", None)
        if manager:
            manager.shutdown(wait=False)
        controller = getattr(self.translation_controller, "_subtitle_video_link_controller", None)
        if controller:
            controller.shutdown()
        if hasattr(self, "_close_retry_timer"):
            self._close_retry_timer.stop()
        event.accept()

    @staticmethod
    def _cancel_page_shutdown(page) -> None:
        """Let a page undo the ``shutdown()`` this refused close asked it for.

        ``shutdown()`` is polled from ``closeEvent`` and is allowed to fail, but
        it leaves the page's queue flagged as shutting down.  Older pages (and
        test doubles) have no ``cancel_shutdown``; skipping them keeps this safe
        to call unconditionally.
        """
        if page is None:
            return
        canceller = getattr(page, "cancel_shutdown", None)
        if callable(canceller):
            canceller()

    def _cancel_translation_closing(self, notice=None) -> None:
        self._close_requested = False
        self._explicit_unsaved_exit = False
        if getattr(self, "_startup_was_incomplete_on_close", False):
            self._startup_aborted = False
            QTimer.singleShot(0, self._advance_startup_step)
        self._close_state_saved = False
        self._session_flush_complete = False
        self._session_flush_pending = False
        self._session_flush_token = getattr(self, "_session_flush_token", 0) + 1
        self.translation_controller._manual_export_request = None
        self.translation_controller._manual_export_pending = False
        if hasattr(self, "_close_retry_timer"):
            self._close_retry_timer.stop()
        controller = getattr(self.translation_controller, "_subtitle_video_link_controller", None)
        if controller:
            controller.cancel_closing()
        self.translation_controller._translation_tasks.cancel_closing()
        for name in ("bili_upload_page", "online_video_page"):
            self._cancel_page_shutdown(getattr(self, name, None))
        resume_restore = getattr(self.translation_controller, "_resume_workspace_restore", None)
        self.translation_controller._resume_workspace_restore = None
        if callable(resume_restore):
            resume_restore()
        if notice is not None:
            close = getattr(notice, "close", None)
            if callable(close):
                close()
        self.translation_controller._start_deferred_auto_translation()
        self.translation_controller._start_deferred_translation_request()
        self.translation_controller._render_translation_capabilities()

    def _retry_requested_close(self):
        if not self._close_requested or self._session_flush_pending:
            return
        if self.translation_controller._translation_tasks.active_task() is not None:
            return
        controller = getattr(self.translation_controller, "_subtitle_video_link_controller", None)
        if controller and not controller.shutdown():
            return
        page = getattr(self, "bili_upload_page", None)
        if page is not None and getattr(getattr(page, "video_session_persistence", None), "busy", False):
            return
        workers = [self.translation_controller._worker, self.translation_controller._batch_worker, self.translation_controller._retranslate_worker, self._check_worker, *self._video_title_workers, *self.translation_controller._batch_export_workers]
        if any(w is not None and getattr(w, "isRunning", lambda: False)() for w in workers):
            return
        self.close()

    def _flush_work_sessions_for_close(self):
        self._session_flush_pending = True
        self._session_flush_token = getattr(self, "_session_flush_token", 0) + 1
        token = self._session_flush_token
        manager = getattr(self.translation_controller, "_translation_session_manager", None)
        remaining = {"subtitle", "video"}
        failures = []
        def done(kind, result=None):
            if sip.isdeleted(self) or token != self._session_flush_token:
                return
            if isinstance(result, Exception) or result is False:
                failures.append(str(result))
            remaining.discard(kind)
            if remaining:
                return
            self._session_flush_pending = False
            if not self._close_requested:
                return
            if failures:
                self._close_retry_timer.stop()
                notice = InfoBar.error(title="本地保存失败", content="关闭前保存未成功。可重试、导出当前字幕，或明确退出。" + "\n".join(failures), parent=self, duration=-1)
                if notice is not None and hasattr(notice, "addWidget"):
                    for label, action in (("重试保存", self._retry_close_save), ("导出字幕", lambda: self.translation_controller._export_cached_translation_source(self.translation_controller._document) if self.translation_controller._document else None), ("返回程序", lambda: self._cancel_translation_closing(notice)), ("仍然退出", self._exit_after_failed_save)):
                        button = PushButton(label, notice)
                        button.clicked.connect(action)
                        notice.addWidget(button)
            else:
                self._session_flush_complete = True
                QTimer.singleShot(0, lambda: self._retry_requested_close()
                    if not sip.isdeleted(self) and token == self._session_flush_token else None)
        def flush_subtitles():
            if sip.isdeleted(self) or token != self._session_flush_token:
                return
            if manager:
                manager.flush_async(lambda result: done("subtitle", result))
            else:
                done("subtitle")
        def video_done(result=None):
            if sip.isdeleted(self) or token != self._session_flush_token:
                return
            done("video", result)
            # Video durability callbacks can publish subtitle references in
            # the GUI queue. Let those callbacks enqueue their writes first.
            if manager:
                QTimer.singleShot(0, flush_subtitles)
            else:
                flush_subtitles()
        page = getattr(self, "bili_upload_page", None)
        flush = getattr(page, "flush_video_session", None)
        if callable(flush):
            flush(video_done)
        else:
            done("video")
            flush_subtitles()

    def _retry_close_save(self):
        if sip.isdeleted(self) or not self._close_requested:
            return
        token = self._session_flush_token
        def retry_done(result=None):
            if (
                sip.isdeleted(self)
                or not self._close_requested
                or token != self._session_flush_token
            ):
                return
            self._flush_work_sessions_for_close()
        manager = getattr(self.translation_controller, "_translation_session_manager", None)
        if manager:
            manager.retry_pending_async(callback=retry_done)
        else:
            retry_done()

    def _exit_after_failed_save(self):
        if ask("退出程序", "仍有本地保存失败。确定放弃本次未保存内容并退出？", self):
            self._explicit_unsaved_exit = True
            self.close()

    def _emit_log_message(self, msg: str) -> None:
        """把 logging 的记录转给 GUI 面板，窗口已析构时安静丢掉。

        这是挂在 root logger 上的处理器的落点，可能被任意线程、任意时刻调用。
        PyQt5 下对已析构的 QObject 调 `signal.emit()` 是**访问违例**——进程当场没，
        stderr 一个字都不留；PySide6 抛的是 RuntimeError，会被处理器的 except 吞掉。
        `destroyed` 那条摘除只在事件循环转起来时才生效，摘干净之前的空档得自己挡。
        """
        if sip.isdeleted(self):
            return
        self.log_message_signal.emit(msg)

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        append_ansi_log(self.workspace_page.log_text, f"[{ts}] {msg}")

    def _on_batch_output_browse(self):
        directory = FileDialog.getExistingDirectory(
            self, "选择批量导出目录"
        )
        if directory:
            self.batch_output_edit.setText(directory)
            self._log(f"批量输出目录: {directory}")

        # `_batch_pack_moved_paths` 不在这里清：它装的不是本轮记账，而是「文件确实
        # 从 A 搬到了 B」这个事实。搬完那一刻若还有 worker 在跑，映射就得挂着等
        # `_apply_deferred_pack_path_moves` 落地；而新一批可以在导出 worker 还活着时
        # 启动（那几处守卫只看 `_batch_worker`），清掉就等于把这次搬迁永久丢弃——
        # 队列和视频投稿页会在整个会话里指着一条已经不存在的路径。

    def _on_api_config_changed(self) -> None:
        """API 表单改完即落盘。

        表单直接编辑 `self.api_config` 这个对象本身，所以这里不需要回读——只负责
        持久化。翻译在途时改配置不影响已经启动的 worker：worker 拿的是开工那一刻
        传进去的 config 引用之外的调用参数。
        """
        self.api_config.save()
        selection = (
            self.api_config.provider,
            resolved_backup_provider(self.api_config),
        )
        previous = getattr(self, "_api_check_provider_selection", None)
        self._api_check_provider_selection = selection
        if previous is not None and selection != previous:
            self._schedule_api_connection_check()
        bili_upload_page = getattr(self, "bili_upload_page", None)
        notify_recommendations = getattr(
            bili_upload_page, "on_api_config_changed", None
        )
        if callable(notify_recommendations):
            notify_recommendations(self.api_config)
        self._translate_missing_video_titles()

    def _schedule_api_connection_check(self) -> None:
        """Coalesce provider changes and keep network checks off the UI thread."""
        if getattr(self, "_api_check_scheduled", False):
            return
        form = getattr(self, "api_settings_form", None)
        if form is None or not hasattr(form, "connection_check_card"):
            return
        self._api_check_scheduled = True

        def check() -> None:
            self._api_check_scheduled = False
            current = getattr(self, "api_settings_form", None)
            if current is not None and not sip.isdeleted(current):
                current.connection_check_card.auto_check()

        QTimer.singleShot(0, check)

    def _on_bili_recommendation_settings_changed(self, *_args) -> None:
        """Pass recommendation settings to the B站 page without persisting yet."""
        page = getattr(self, "bili_upload_page", None)
        apply_options = getattr(page, "set_recommendation_automatic_options", None)
        category = getattr(self, "chk_bili_auto_category_recommendation", None)
        tags = getattr(self, "chk_bili_auto_tag_recommendation", None)
        if callable(apply_options) and category is not None and tags is not None:
            apply_options(category=category.isChecked(), tags=tags.isChecked())
        apply_prompt_compact = getattr(page, "set_recommendation_prompt_compact", None)
        compact_prompt = getattr(
            self, "chk_bili_compact_recommendation_prompt", None
        )
        if callable(apply_prompt_compact) and compact_prompt is not None:
            apply_prompt_compact(compact_prompt.isChecked())

    def _on_theme_combo_changed(self, *_args) -> None:
        value = self.theme_combo.currentData()
        theme = {
            "auto": Theme.AUTO,
            "light": Theme.LIGHT,
            "dark": Theme.DARK,
        }.get(value)
        if theme is not None and qconfig.themeMode.value != theme:
            set_fluent_theme(theme)

    def _sync_theme_combo(self) -> None:
        """把下拉框对齐到当前主题，不触发 currentIndexChanged。"""
        combo = getattr(self, "theme_combo", None)
        if combo is None:
            return
        index = combo.findData(self._current_theme_value())
        if index >= 0 and index != combo.currentIndex():
            combo.blockSignals(True)
            combo.setCurrentIndex(index)
            combo.blockSignals(False)

    def _apply_preview_appearance(self) -> None:
        """把「每格行数 / 字号」下发给预览表。

        两者都只改看到的样子：行高由字号和行数算死，超出的文字省略显示，导出的
        SRT 一个字都不变。
        """
        table = getattr(self.workspace_page, "preview_table", None)
        if table is None:
            return
        lines = self.preview_density_combo.currentData()
        table.set_appearance(
            visible_lines=int(lines) if lines else DEFAULT_VISIBLE_LINES,
            font_size=self.preview_font_spin.value(),
        )

    def _on_preview_appearance_changed(self, *_args) -> None:
        self._apply_preview_appearance()
        self._sync_preview_appearance_controls()

    def _on_preview_appearance_flyout_changed(self, lines: int, font_size: int) -> None:
        """浮出面板改了值：写回设置页的控件，由它统一往下发。

        设置页那两个控件是这组值的唯一存放处（保存时也是从它们读），面板只是
        另一个入口，不自己持有状态。
        """
        index = self.preview_density_combo.findData(lines)
        if index >= 0:
            self.preview_density_combo.setCurrentIndex(index)
        self.preview_font_spin.setValue(font_size)

    def _sync_preview_appearance_controls(self) -> None:
        """设置页和预览区浮出面板是同一份设置的两个入口，改完互相对齐。"""
        flyout = getattr(self.workspace_page, "preview_appearance_flyout", None)
        if flyout is not None:
            flyout.sync_from(
                self.preview_density_combo.currentData(),
                self.preview_font_spin.value(),
            )

    def _on_batch_mode_changed(self, index: int):
        defaults = {0: 1000, 1: 3000, 2: 100}
        self.batch_limit_spin.setValue(defaults.get(index, 1000))

    def _on_post_process_settings_changed(self, *_args) -> None:
        """设置页的排版控件改动：交给翻译控制器重排内存中的字幕。"""
        self.translation_controller._on_post_process_settings_changed(*_args)

    def _refresh_term_preset_controls(self) -> None:
        combo = getattr(self, "term_preset_combo", None)
        if combo is None:
            return
        combo.blockSignals(True)
        combo.clear()
        selected_index = 0
        for index, preset in enumerate(self._term_preset_catalog.list()):
            combo.addItem(preset.name, userData=preset.id)
            if preset.id == self._current_term_preset_id:
                selected_index = index
        combo.setCurrentIndex(selected_index)
        combo.blockSignals(False)
        is_default = self._current_term_preset_id == DEFAULT_PRESET_ID
        editable = self._term_preset_change_allowed()
        combo.setEnabled(editable)
        self.btn_term_preset_create.setEnabled(editable)
        self.btn_term_preset_copy.setEnabled(editable)
        self.btn_term_preset_rename.setEnabled(editable and not is_default)
        self.btn_term_preset_delete.setEnabled(editable and not is_default)

    def _persist_current_term_preset(self, preset_id: Optional[str] = None) -> None:
        data = self._settings_store.load()
        data["current_term_preset_id"] = preset_id or self._current_term_preset_id
        self._settings_store.save(data)

    def _activate_term_preset(
        self,
        preset_id: str,
        *,
        persist: bool = True,
        show_error: bool = True,
    ) -> bool:
        """Load both tables before replacing either live manager."""
        if preset_id == self._current_term_preset_id:
            self._refresh_term_preset_controls()
            return True
        if not self._term_preset_change_allowed():
            self._refresh_term_preset_controls()
            return False
        try:
            tables = self._term_preset_catalog.open(preset_id)
            if persist:
                self._persist_current_term_preset(preset_id)
        except Exception as exc:
            logger.exception("[terms:preset] 切换失败 | id=%s", preset_id)
            self._refresh_term_preset_controls()
            if show_error:
                InfoBar.error(
                    title="预设切换失败",
                    content=str(exc),
                    parent=self,
                    duration=-1,
                )
            return False

        self.glossary = tables.glossary
        self.proper_noun_manager = tables.proper_nouns
        self._current_term_preset_id = preset_id
        self._refresh_term_preset_controls()
        if hasattr(self, "glossary_count_label"):
            self._sync_glossary_ui()
            self._sync_proper_noun_ui()
        return True

    def _term_preset_change_allowed(self) -> bool:
        # 业务结果先于 QThread.finished 到达。任务直到物理线程完成并从注册表清理
        # 才真正结束；在 terminal/draining 缝隙提前切换会破坏“整次运行同一预设”。
        return self.translation_controller._translation_tasks.active_task() is None

    def _on_term_preset_selected(self, _index: int) -> None:
        preset_id = self.term_preset_combo.currentData()
        if not isinstance(preset_id, str) or preset_id == self._current_term_preset_id:
            return
        if not self._term_preset_change_allowed():
            self._refresh_term_preset_controls()
            return
        if self._activate_term_preset(preset_id):
            self._log(f"已切换术语预设: {self.term_preset_combo.currentText()}")

    def _on_create_term_preset(self) -> None:
        if not self._term_preset_change_allowed():
            return
        name = ask_preset_name(self, "新建术语预设")
        if name is None:
            return
        try:
            preset = self._term_preset_catalog.create(name)
            self._activate_term_preset(preset.id)
        except Exception as exc:
            InfoBar.error(title="新建失败", content=str(exc), parent=self, duration=-1)

    def _on_copy_term_preset(self) -> None:
        if not self._term_preset_change_allowed():
            return
        current_name = self.term_preset_combo.currentText()
        name = ask_preset_name(self, "复制术语预设", f"{current_name} 副本")
        if name is None:
            return
        try:
            self._term_preset_catalog.validate_creation(
                name, TermTables(self.glossary, self.proper_noun_manager))
            rules = self.glossary.rules
            decision = approve_glossary(rules, "copy", self._term_preset_catalog.copy_target(name), self)
            if decision is None:
                return
            preset = self._term_preset_catalog.create(
                name,
                TermTables(self.glossary, self.proper_noun_manager),
                risk_decision=decision,
            )
            self._activate_term_preset(preset.id)
        except Exception as exc:
            InfoBar.error(title="复制失败", content=str(exc), parent=self, duration=-1)

    def _on_rename_term_preset(self) -> None:
        if (
            not self._term_preset_change_allowed()
            or self._current_term_preset_id == DEFAULT_PRESET_ID
        ):
            return
        name = ask_preset_name(
            self, "重命名术语预设", self.term_preset_combo.currentText()
        )
        if name is None:
            return
        try:
            self._term_preset_catalog.rename(self._current_term_preset_id, name)
            self._refresh_term_preset_controls()
        except Exception as exc:
            InfoBar.error(title="重命名失败", content=str(exc), parent=self, duration=-1)

    def _on_delete_term_preset(self) -> None:
        if not self._term_preset_change_allowed():
            return
        preset_id = self._current_term_preset_id
        if preset_id == DEFAULT_PRESET_ID:
            return
        name = self.term_preset_combo.currentText()
        if not ask(
            "删除术语预设",
            f"确定删除“{name}”吗？此操作无法撤销。",
            self,
            yes_text="删除",
            no_text="取消",
        ):
            return
        if not self._activate_term_preset(DEFAULT_PRESET_ID):
            return
        try:
            self._term_preset_catalog.delete(preset_id)
            self._refresh_term_preset_controls()
        except Exception as exc:
            InfoBar.error(title="删除失败", content=str(exc), parent=self, duration=-1)

    def _on_import_glossary(self):
        path, _ = FileDialog.getOpenFileName(
            self, "导入字段替换规则", "", "JSON 文件 (*.json)"
        )
        if path:
            manager = self.glossary
            snapshot = manager.items
            load_failed = manager.load_failed
            try:
                candidates = manager.read_items(path)
            except Exception as e:
                manager.set_items(snapshot)
                manager._auto_load_failed = load_failed
                InfoBar.error(title="导入错误", content=str(e), parent=self, duration=-1)
                return
            try:
                decision = approve_glossary(candidates, "save", manager.default_path, self)
                if decision is None:
                    return
                if manager is not self.glossary:
                    raise ValueError("目标预设已变化，请重新导入")
                commit_glossary(manager, candidates, decision, replace_failed=True)
            except Exception as e:
                logger.exception("[main_window] 保存导入的字段替换规则失败: %s", e)
                manager.set_items(snapshot)
                manager._auto_load_failed = load_failed
                InfoBar.error(title="保存失败", content=str(e), parent=self, duration=-1)
                return
            count = len(self.glossary.rules)
            self._on_terms_changed("glossary")
            self._log(f"字段替换规则已加载: {count} 条规则，来自 {path}")

    def _on_manage_glossary(self):
        manager = self.glossary
        snapshot = manager.items
        dlg = GlossaryDialog(
            self.glossary,
            self,
            source_language=self.source_lang_combo.currentText(),
        )
        if exec_modal(dlg, "GlossaryDialog", self) == GlossaryDialog.Accepted:
            try:
                if manager is not self.glossary or getattr(dlg, "manager", manager) is not manager:
                    raise ValueError("目标预设已变化，请重新保存")
                decision = getattr(dlg, "risk_decision", None)
                candidates = getattr(dlg, "pending_items", self.glossary.rules)
                if decision is None:
                    decision = approve_glossary(candidates, "save", self.glossary.default_path, self)
                    if decision is None:
                        manager.set_items(snapshot)
                        return
                commit_glossary(self.glossary, candidates, decision)
            except Exception as e:
                logger.exception("[main_window] 保存字段替换规则失败: %s", e)
                manager.set_items(snapshot)
                InfoBar.error(title="保存失败", content=str(e), parent=self, duration=-1)
                return
            count = len(self.glossary.rules)
            self._on_terms_changed("glossary")
            self._log(f"字段替换规则已更新: {count} 条规则")

    def _sync_proper_noun_ui(self):
        count = len(self.proper_noun_manager.entries)
        self.proper_noun_count_label.setText(f"专有名词: {count}")
        self.chk_use_proper_nouns.setEnabled(count > 0)
        if count == 0:
            self.chk_use_proper_nouns.setChecked(False)
        elif not self.chk_use_proper_nouns.isChecked() and self._use_proper_noun_preference:
            self.chk_use_proper_nouns.setChecked(True)

    def _on_import_proper_noun(self):
        path, _ = FileDialog.getOpenFileName(
            self, "导入专有名词表", "", "JSON 文件 (*.json)"
        )
        if path:
            try:
                self.proper_noun_manager.load(path)
                count = len(self.proper_noun_manager.entries)
                self._sync_proper_noun_ui()
                self.proper_noun_manager.auto_save()
                self._log(f"专有名词表已加载: {count} 条，来自 {path}")
            except Exception as e:
                InfoBar.error(title="导入错误", content=str(e), parent=self, duration=-1)

    def _on_manage_proper_noun(self):
        dlg = ProperNounDialog(self.proper_noun_manager, self)
        if exec_modal(dlg, "ProperNounDialog", self) == ProperNounDialog.Accepted:
            count = len(self.proper_noun_manager.entries)
            self._sync_proper_noun_ui()
            self.proper_noun_manager.auto_save()
            self._log(f"专有名词表已更新: {count} 条")

    # -- 本地字幕检查 ------------------------------------------------------
    @staticmethod
    def _document_key(path: str) -> str:
        return normalize_path(path) if path else ""

    def _begin_check_request(self, srt_path: str) -> Dict[str, Any]:
        """Stamp a new (path, token) pair; later tokens supersede earlier ones."""
        key = self._document_key(srt_path)
        self._check_token_seq += 1
        self._check_tokens[key] = self._check_token_seq
        return {"path": srt_path, "key": key, "token": self._check_token_seq}

    def _subtitle_snapshot_for(self, srt_path: str) -> Optional[SubtitleSnapshot]:
        """检查必须绑定**当前内存预览**：字段替换处理后的文本、以及合并/删除
        过的行都还没写回磁盘。已被规则纠正的文本不应再作为原始错误出现。"""
        document = self.translation_controller._document
        if document is None or document.path != srt_path or not document.subtitles:
            document = self.translation_controller._document_manager.get(srt_path)
        if document is None or not document.subtitles:
            return None
        return SubtitleSnapshot.from_subtitles(
            srt_path,
            document.subtitles,
            source_language=self.source_lang_combo.currentText(),
            target_language=self.target_lang_combo.currentText(),
        )

    def _cancel_check(self) -> None:
        """请求停止在跑的检查；worker 在词典加载与每条 cue 边界响应。"""
        worker = self._check_worker
        if worker is None or not worker.isRunning():
            return
        worker.stop()
        self.btn_check_subtitles.setEnabled(False)
        self.btn_check_subtitles.setText("正在停止...")
        self._log("正在停止字幕检查...")

    def _on_check_subtitles(self):
        """「检查字幕与人名」：纯本地，不检查 API 配置，也不访问网络。

        检查进行中再次点击就是停止——检查跑在后台线程里，没有这个入口用户
        除了关掉整个程序没有别的办法收手。
        """
        if self._check_worker is not None and self._check_worker.isRunning():
            self._cancel_check()
            return
        srt_path = (self.translation_controller._document_manager.active_path or "")
        if not srt_path:
            InfoBar.error(title="错误", content="请先选择一个 SRT 文件。", parent=self, duration=3000)
            return
        snapshot = self._subtitle_snapshot_for(srt_path)
        if snapshot is None:
            InfoBar.error(
                title="错误",
                content="当前文件没有可检查的字幕，请先加载 SRT。",
                parent=self, duration=3000,
            )
            return

        self.btn_check_subtitles.setText("停止检查")
        self._log("正在检查字幕与人名（本地）...")
        request = self._begin_check_request(srt_path)
        worker = SubtitleCheckWorker(
            snapshot=snapshot,
            token=request["token"],
            # 专有名词表中的 source 参与「已知名称」判定；在任务开始时冻结。
            project_names=[entry.source for entry in self.proper_noun_manager.entries],
            # 词典组合改了不必清缓存：磁盘层缓存 key 里的 file_revision 摘的是
            # 实际加载的那几个 dic/aff，换组合天然落到另一个 key 上。
            dictionary_ids=self._spell_dictionary_ids(),
        )
        self._check_worker = worker
        worker.log_signal.connect(self._log)
        worker.finished_signal.connect(self._on_check_done)
        worker.error_signal.connect(self._on_check_error)
        worker.finished.connect(lambda w=worker: self._on_check_worker_finished(w))
        worker.start()

    def _on_check_worker_finished(self, worker) -> None:
        if worker is self._check_worker:
            self._check_worker = None
        self._reset_check_button()

    def _reset_check_button(self) -> None:
        self.btn_check_subtitles.setText(CHECK_SUBTITLES_LABEL)
        self.btn_check_subtitles.setEnabled(True)

    def _on_check_done(self, payload: dict):
        try:
            self._reset_check_button()
            if not isinstance(payload, dict) or "report" not in payload:
                self._log("已忽略缺少来源信息的检查结果。")
                return
            request_path = payload.get("path") or ""
            key = self._document_key(request_path)
            token = payload.get("token")
            # 结果必须回到发起请求的那个文件，且必须是最新一次请求。
            if not key or self._check_tokens.get(key) != token:
                self._log("已忽略过期的字幕检查结果。")
                return
            snapshot = self._subtitle_snapshot_for(request_path)
            if (
                snapshot is not None
                and payload.get("document_digest")
                and snapshot.document_digest != payload["document_digest"]
            ):
                self._log("字幕在检查期间发生变化，结果已作废，请重新检查。")
                InfoBar.warning(
                    title="字幕已变化",
                    content="检查期间字幕内容发生变化，请重新检查。",
                    parent=self, duration=6000,
                )
                return

            report = payload["report"]
            self._log(f"字幕检查完成: {report.counts}")
            dialog = SubtitleCheckDialog(
                report,
                self.glossary,
                self.proper_noun_manager,
                parent=self,
                on_terms_changed=self._on_terms_changed,
                # 建议是按需算的：扫描阶段只定位未知词，用户点「添加」时才对
                # 那一个词求 Hunspell 建议。词层随报告一起交进来。
                word_lists=payload.get("word_lists"),
            )
            exec_modal(dialog, "SubtitleCheckDialog", self)
        except Exception as e:
            logger.exception("[main_window:_on_check_done] 处理检查结果时出错: %s", e)
            self._log(f"错误: 处理检查结果失败: {e}")
            InfoBar.error(
                title="内部错误",
                content=f"处理检查结果时出错:\n{e}",
                parent=self, duration=-1,
            )

    def _on_check_error(self, error: str):
        self._reset_check_button()
        InfoBar.error(title="字幕检查失败", content=error, parent=self, duration=-1)
        self._log(f"字幕检查失败: {error}")

    # -- 规则变化后的文档刷新 ----------------------------------------------
    def _on_terms_changed(self, table: str) -> None:
        """确认窗口保存一条规则后立即调用。

        翻译进行中时只记一个标记：当前 worker 用的是启动时冻结的旧规则快照，
        中途改内存文档会让在途批次的结果对不上行。任务结束后统一刷新。
        """
        self._sync_glossary_ui()
        self._sync_proper_noun_ui()
        if table != "glossary":
            return
        if self.translation_controller._translation_in_flight():
            self.translation_controller._pending_term_refresh = True
            self._log("翻译进行中：新规则已保存，将在任务结束后应用到当前文档。")
            return
        self.translation_controller._refresh_documents_for_terms()

    def _refresh_glossary_count(self) -> None:
        if hasattr(self, "glossary_count_label"):
            self._sync_glossary_ui()

    def _get_batch_config(self) -> BatchConfig:
        mode_map = {
            0: BATCH_MODE_TOKENS,
            1: BATCH_MODE_CHARS,
            2: BATCH_MODE_FIXED,
        }
        mode = mode_map.get(self.batch_mode_combo.currentIndex(), BATCH_MODE_TOKENS)
        limit = self.batch_limit_spin.value()
        config = BatchConfig(mode=mode, context_size=self.context_size_spin.value())
        if mode == BATCH_MODE_FIXED:
            config.max_count = limit
        elif mode == BATCH_MODE_CHARS:
            config.max_chars = limit
        else:
            config.max_tokens = limit
        return config

    def _get_glossary_mode(self) -> str:
        if self.radio_prompt_only.isChecked():
            return GLOSSARY_MODE_PROMPT_ONLY
        if self.radio_replace_only.isChecked():
            return GLOSSARY_MODE_REPLACE_ONLY
        return GLOSSARY_MODE_PRE_PROMPT_POST

    def _bili_recommendation_knowledge_options(self) -> Dict[str, object]:
        """Freeze enabled glossary and proper-noun options for a B站 request."""
        snapshot = TranslationRunSnapshot.capture(
            api_config=self.api_config,
            translate_config=self._build_translate_config(),
            glossary=(
                self.glossary if self.chk_use_glossary.isChecked() else None
            ),
            proper_noun_manager=(
                self.proper_noun_manager
                if self.chk_use_proper_nouns.isChecked()
                else None
            ),
        )
        config = snapshot.translate_config
        return {
            "glossary": snapshot.glossary,
            "proper_noun_manager": snapshot.proper_noun_manager,
            "glossary_mode": config.glossary_mode,
            "prompt_force_all": config.glossary_prompt_force_all,
            "prompt_similarity": config.glossary_prompt_similarity,
            "prompt_min_matching_chars": config.glossary_prompt_min_matching_chars,
            "proper_noun_prompt_force_all": config.proper_noun_prompt_force_all,
            "proper_noun_prompt_similarity": config.proper_noun_prompt_similarity,
            "proper_noun_prompt_min_matching_chars": (
                config.proper_noun_prompt_min_matching_chars
            ),
        }

    def _on_glossary_force_all_toggled(self, checked: bool) -> None:
        """强制全量注入时跳过编辑距离筛选，两个筛选控件同步禁用。"""
        self.glossary_similarity_spin.setEnabled(not checked)
        self.glossary_min_chars_spin.setEnabled(not checked)

    def _on_proper_noun_force_all_toggled(self, checked: bool) -> None:
        """专有名词全量注入时只禁用它自己的两个筛选控件。"""
        self.proper_noun_similarity_spin.setEnabled(not checked)
        self.proper_noun_min_chars_spin.setEnabled(not checked)

    def _policy_config(self) -> PolicyConfig:
        """当前 UI 状态对应的准入策略快照。"""
        return PolicyConfig(
            use_glossary=self.chk_use_glossary.isChecked(),
            use_proper_nouns=self.chk_use_proper_nouns.isChecked(),
            glossary_mode=self._get_glossary_mode(),
            prompt_force_all=self.chk_glossary_force_all.isChecked(),
            prompt_similarity=self.glossary_similarity_spin.value() / 100.0,
            prompt_min_matching_chars=self.glossary_min_chars_spin.value(),
            proper_noun_prompt_force_all=self.chk_proper_noun_force_all.isChecked(),
            proper_noun_prompt_similarity=self.proper_noun_similarity_spin.value() / 100.0,
            proper_noun_prompt_min_matching_chars=self.proper_noun_min_chars_spin.value(),
        )

    def _source_rules(
        self,
        *,
        policy_config: Optional[PolicyConfig] = None,
        glossary=None,
    ) -> List[Any]:
        """指定策略下用于翻译前精确替换的有序规则。"""
        return enabled_pre_replace_rules(
            self.glossary if glossary is None else glossary,
            policy_config or self._policy_config(),
        )

    def _translate_missing_video_titles(self) -> None:
        if not self._startup_complete or self._startup_aborted or self.translation_controller._translation_tasks.closing or getattr(self.translation_controller, "_workspace_restoring", False):
            return
        if not self.api_config.is_ready():
            return
        request_automatic = getattr(
            self.bili_upload_page, "request_automatic_submissions", None
        )
        if callable(request_automatic):
            request_automatic()
        else:
            self.bili_upload_page.request_missing_titles()

    def _translate_video_title(self, video_key: str, title: str) -> None:
        """Translate one full video title for the unified submission page.

        Export filenames sanitize a copy of this title only when an SRT is
        about to be written, preserving the full submission title here.

        ``video_key`` pins the result to the video that was actually
        requested — the visible video in the form can change while the
        worker is running (another discovery arriving, the user switching
        the selector), so the result must not land wherever happens to be
        on screen when the worker finishes.

        Requests for different videos run concurrently. One video makes one
        primary API call for its title translation and submission suggestions, and
        a single shared worker slot turned that into a dead 「翻译标题」按钮
        for every video, with the click silently dropped.  The form page
        refuses a second request for the *same* video, which is the only case
        where two requests would actually collide.
        """
        if self.translation_controller._translation_tasks.closing:
            self.bili_upload_page.cancel_title_request(
                video_key,
                schedule_recommendations=False,
                candidate_state="cancelled",
            )
            return
        if not self.api_config.is_ready():
            self.bili_upload_page.cancel_title_request(
                video_key,
                retryable=True,
                schedule_recommendations=False,
            )
            InfoBar.error(title="错误", content="请先配置 API 设置。", parent=self, duration=3000)
            return
        recommendation_context = (
            self.bili_upload_page.submission_recommendation_request(video_key)
        )
        source_lang = (
            str(recommendation_context.get("source_lang", ""))
            if recommendation_context is not None
            else self.source_lang_combo.currentText()
        )
        target_lang = (
            str(recommendation_context.get("target_lang", ""))
            if recommendation_context is not None
            else self.target_lang_combo.currentText()
        )
        glossary = self.glossary if self.chk_use_glossary.isChecked() else None
        proper_noun_manager = (
            self.proper_noun_manager if self.chk_use_proper_nouns.isChecked() else None
        )
        cache_key = f"title|{source_lang}|{target_lang}"
        include_category = bool(
            recommendation_context is not None
            and recommendation_context.get("include_category", False)
        )
        include_tags = bool(
            recommendation_context is not None
            and recommendation_context.get("include_tags", False)
        )
        include_title = bool(
            recommendation_context is None
            or recommendation_context.get("include_title", True)
        )
        self.bili_upload_page.set_title_request_pending(video_key, True)
        worker = FilenameTranslateWorker(
            tasks=[{"path": "video_title", "stem": title, "cache_key": cache_key, "title_mode": True}],
            api_config=self.api_config,
            source_lang=source_lang,
            target_lang=target_lang,
            glossary=glossary,
            proper_noun_manager=proper_noun_manager,
            glossary_mode=self._get_glossary_mode(),
            prompt_force_all=self.chk_glossary_force_all.isChecked(),
            prompt_similarity=self.glossary_similarity_spin.value() / 100.0,
            prompt_min_matching_chars=self.glossary_min_chars_spin.value(),
            proper_noun_prompt_force_all=self.chk_proper_noun_force_all.isChecked(),
            proper_noun_prompt_similarity=self.proper_noun_similarity_spin.value() / 100.0,
            proper_noun_prompt_min_matching_chars=self.proper_noun_min_chars_spin.value(),
            video_recommendation_context=recommendation_context,
        )
        self._video_title_workers.add(worker)
        self._video_title_workers_by_key[video_key] = worker
        self.bili_upload_page.title_request_worker_started(video_key)

        def finish(results: Dict[str, object]) -> None:
            result = results.get(cache_key)
            if isinstance(result, VideoSubmissionRecommendation):
                if not include_title or include_category or include_tags:
                    self.bili_upload_page.apply_submission_recommendation(
                        video_key, result
                    )
                else:
                    self.bili_upload_page.set_translated_title(
                        video_key, result.translated_title
                    )
                return
            translated = result if isinstance(result, str) else ""
            if not translated:
                # ``translate_filename`` returns None when both APIs failed and
                # when the run was stopped; the key is present either way, so a
                # ``.get(cache_key, title)`` default never fires.  Writing that
                # None through would silently blank the field after a multi-
                # minute wait and leave None in the record's edits.
                fail(
                    "推荐服务未返回结果（可能超时、连接失败或已取消）"
                    if not include_title
                    else "翻译服务未返回结果（可能超时、连接失败或已取消）"
                )
                return
            self.bili_upload_page.set_translated_title(video_key, translated)

        def fail(error: str) -> None:
            is_cancelled = getattr(
                self.bili_upload_page, "is_title_request_cancelled", None
            )
            was_cancelled = bool(
                is_cancelled(video_key) if callable(is_cancelled) else False
            )
            self.bili_upload_page.cancel_title_request(
                video_key, candidate_state="failed"
            )
            if was_cancelled:
                return
            operation = "标题翻译" if include_title else "投稿推荐"
            self._log(f"[视频投稿] {operation}失败: {error}")
            InfoBar.error(
                title="投稿推荐失败" if not include_title else "标题翻译失败",
                content=error,
                parent=self,
                duration=5000,
            )

        worker.finished_signal.connect(finish)
        worker.error_signal.connect(fail)
        # ``finished_signal`` / ``error_signal`` are emitted from inside ``run()``
        # while the thread is still alive, and ``self._video_title_workers`` holds
        # the only Python reference to it.  Releasing it there dropped the refcount
        # to zero mid-run: ``~QThread()`` then hit Qt's qFatal "Destroyed while
        # thread is still running" and killed the process without a traceback,
        # while ``closeEvent``'s ``isRunning()`` guard saw an empty set and let the
        # window close over a live thread.  Release on the physical
        # ``QThread.finished`` instead -- the same protocol as the other five
        # workers in this file.
        worker.finished.connect(
            lambda w=worker, key=video_key: self._on_video_title_worker_finished(w, key)
        )
        try:
            worker.start()
        except Exception as e:
            # ``finished`` never fires for a thread that failed to start, so the
            # reference has to be dropped here or the feature stays wedged for
            # the rest of the session.
            self._on_video_title_worker_finished(worker, video_key)
            fail(str(e))

    def _on_video_title_worker_finished(
        self, worker: FilenameTranslateWorker, request_key: str | None = None
    ) -> None:
        self._video_title_workers.discard(worker)
        if request_key is not None:
            if self._video_title_workers_by_key.get(request_key) is worker:
                self._video_title_workers_by_key.pop(request_key, None)
            self.bili_upload_page.title_request_worker_finished(request_key)

    def _cancel_video_title_request(self, request_key: str) -> None:
        worker = self._video_title_workers_by_key.get(request_key)
        if worker is not None:
            worker.request_stop()

    # ------------------------------------------------------- 运行配置快照
    def _build_translate_config(self) -> TranslateConfig:
        """当前控件状态对应的翻译配置。只在快照入口里调用。"""
        return TranslateConfig(
            source_lang=self.source_lang_combo.currentText(),
            target_lang=self.target_lang_combo.currentText(),
            batch=self._get_batch_config(),
            max_retries=3 if self.chk_auto_retry.isChecked() else 1,
            force_json=self.chk_force_json.isChecked(),
            use_glossary=self.chk_use_glossary.isChecked(),
            glossary_mode=self._get_glossary_mode(),
            glossary_prompt_force_all=self.chk_glossary_force_all.isChecked(),
            glossary_prompt_similarity=self.glossary_similarity_spin.value() / 100.0,
            glossary_prompt_min_matching_chars=self.glossary_min_chars_spin.value(),
            use_proper_nouns=self.chk_use_proper_nouns.isChecked(),
            proper_noun_prompt_force_all=self.chk_proper_noun_force_all.isChecked(),
            proper_noun_prompt_similarity=self.proper_noun_similarity_spin.value() / 100.0,
            proper_noun_prompt_min_matching_chars=self.proper_noun_min_chars_spin.value(),
            target_visual_chars=self.target_chars_spin.value(),
            hard_max_visual_chars=self.hard_max_chars_spin.value(),
            preserve_model_linebreaks=self.radio_keep_wrap.isChecked(),
            context_revision=self.context_revision_combo.currentData(),
            skip_duplicate_subtitles=self.chk_skip_duplicate_subtitles.isChecked(),
            duplicate_subtitle_threshold=self.duplicate_subtitle_threshold_spin.value(),
            remove_terminal_period=self.chk_remove_terminal_period.isChecked(),
            low_cost_mode=self.chk_low_cost_mode.isChecked(),
        )
