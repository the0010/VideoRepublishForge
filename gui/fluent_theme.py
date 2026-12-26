from __future__ import annotations

import gc
import weakref
from contextlib import contextmanager
from typing import Callable

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QObject, QRectF, Qt, pyqtSignal as Signal
from PyQt5.QtGui import QColor, QFont, QLinearGradient, QPainter, QPalette, QPen
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QFrame,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QToolButton,
    QToolTip,
    QWidget,
)

from qfluentwidgets import (
    CardWidget,
    SettingCard,
    SettingCardGroup,
    Theme,
    isDarkTheme,
    qconfig,
    setTheme,
    setThemeColor,
)
from qfluentwidgets.common.style_sheet import (
    StyleSheetBase, addStyleSheet, getStyleSheet, styleSheetManager,
)
from qfluentwidgets.components.widgets.menu import MenuActionListWidget, RoundMenu
from gui.design_tokens import (
    PAGE_TITLE_PIXEL_SIZE,
    PANE_ROW_LIST_NAMES,
    get_accent_color,
    set_accent_color,
    surface_row_line_color,
    swiss_colors,
)
from subforge_app.accent_colors import normalize_accent_color
from gui.font_weight import base_font_stylesheet, set_font_bold
from gui.theme_surfaces import (
    apply_control_opacity, control_color, control_qss_color, control_window,
    has_background, qss_color, surface_color, surface_qss_color, surface_opacity,
    control_opacity,
)
from gui.accent_controls import apply_accent_control_colors


@contextmanager
def _defer_widget_collection():
    """Keep Qt destruction callbacks out of Fluent's weak-registry snapshot.

    Fluent 1.11.2 explicitly removes a widget on ``destroyed``. Automatic cyclic
    GC can trigger that callback while ``updateStyleSheet`` builds its item list,
    invalidating the iterator. Defer only automatic collection during the public
    theme operation, and preserve the caller's collection state.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


class ThemeChangeNotifier(QObject):
    """通知 MainWindow / TableRenderer 在主题切换后刷新行内颜色。"""

    theme_changed = Signal()


_notifier: ThemeChangeNotifier | None = None
_subscribed = False
_bootstrapped = False
_swiss_polish_filter: QObject | None = None
# _refresh_theme_dependent_styles 的执行计数。apply_fluent_theme 用它判断
# qconfig.themeChanged 有没有替自己刷过一遍，避免启动时白刷两次。
_refresh_epoch = 0
_dynamic_style_widgets: weakref.WeakSet[QWidget] = weakref.WeakSet()
_dynamic_style_states: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_background_style_states: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_accent_widgets: weakref.WeakSet[QWidget] = weakref.WeakSet()


class _DynamicWidgetStyleSheet(StyleSheetBase):
    """A per-widget style source that resolves current tokens when repolished."""

    def __init__(self, widget: QWidget, builder: Callable[[QWidget, bool], str]):
        super().__init__()
        self._widget = weakref.ref(widget)
        self._builder = builder

    def path(self, theme=Theme.AUTO):
        del theme
        return ""

    def content(self, theme=Theme.AUTO) -> str:
        widget = self._widget()
        if widget is None or sip.isdeleted(widget):
            return ""
        if theme == Theme.AUTO:
            theme = qconfig.theme
        return self._builder(widget, theme == Theme.DARK)


def _register_dynamic_style(
    widget: QWidget,
    builder: Callable[[QWidget, bool], str],
    registered_property: str,
) -> None:
    if sip.isdeleted(widget) or widget.property(registered_property):
        return
    if isinstance(widget, QMenu):
        # Native menus need a composited window for their rgba fill to reveal
        # the parent window. Opaque fills keep the ordinary menu interaction.
        widget.setAttribute(Qt.WA_TranslucentBackground)
    addStyleSheet(widget, _DynamicWidgetStyleSheet(widget, builder))
    if not sip.isdeleted(widget):
        widget.setProperty(registered_property, True)
        _dynamic_style_widgets.add(widget)
        _dynamic_style_states[widget] = _widget_style_state(widget)


def _widget_style_state(widget: QWidget) -> tuple:
    window = widget.window()
    owner = control_window(widget)
    background = has_background(widget)
    return (
        id(window), id(owner), _is_dark(), get_accent_color(), background,
        surface_opacity(widget) if background else 100,
        control_opacity(widget) if has_background(owner) else 100,
        owner.property("_vrfPopupBlurRadius") if owner is not None else None,
        owner.property("_vrfPopupOpacity") if owner is not None else None,
    )


def refresh_widget_theme_style(widget: QWidget) -> bool:
    """Resolve pending QSS before a widget or its viewport paints.

    Fluent's lazy watcher only sees Paint on the registered widget. Scroll
    areas paint through their viewports, so their own dirty QSS can otherwise
    survive a theme change until an unrelated interaction repolishes them.
    """
    if sip.isdeleted(widget) or widget.property("_swissPolishGuard"):
        return False
    dynamic = widget in _dynamic_style_widgets
    state = _widget_style_state(widget) if dynamic else None
    if not widget.property("dirty-qss") and (
        not dynamic or _dynamic_style_states.get(widget) == state
    ):
        return False
    if widget not in styleSheetManager.widgets:
        return False
    widget.setProperty("_swissPolishGuard", True)
    try:
        widget.setProperty("dirty-qss", False)
        qss = getStyleSheet(styleSheetManager.source(widget))
        if base_font_stylesheet(widget) != qss:
            widget.setStyleSheet(qss)
        if not sip.isdeleted(widget) and dynamic:
            _dynamic_style_states[widget] = state
        if isinstance(widget, QAbstractScrollArea) and not sip.isdeleted(widget):
            widget.viewport().update()
            if hasattr(widget, "horizontalHeader"):
                widget.horizontalHeader().viewport().update()
                widget.verticalHeader().viewport().update()
    finally:
        if not sip.isdeleted(widget):
            widget.setProperty("_swissPolishGuard", False)
    return True


def theme_change_notifier() -> ThemeChangeNotifier:
    """返回全局主题变化通知器（懒构造，确保 QObject 在 QApplication 之后创建）。"""
    global _notifier
    if _notifier is None:
        _notifier = ThemeChangeNotifier()
    return _notifier


def apply_fluent_theme(
    app: QApplication,
    theme: Theme = Theme.AUTO,
    *,
    accent_color: object | None = None,
    font_bold: bool | None = None,
) -> None:
    """Apply Fluent theme.

    qfluentwidgets 主题接管所有 Fluent 控件（PushButton/LineEdit/CheckBox/
    ComboBox/ProgressBar/HeaderCardWidget 等）的外观与动画；本函数仅保留
    一组 LOCAL_QSS（按主题分浅/深两套）为原生控件（QDialog/QListWidget/
    QTableWidget/QPlainTextEdit/QScrollBar/QHeaderView 等）兜底，并保留
    muted 标签与 danger 按钮的语义样式。

    主题策略默认 Theme.AUTO —— 跟随 Windows 系统浅/深色设置；可在系统配置
    中通过 `theme` 字段覆盖为 `light` / `dark` / `auto`。本函数还订阅
    `qconfig.themeChanged`，主题切换时自动重新应用对应 QSS 并通过
    `theme_change_notifier()` 广播给需要刷新行内颜色的组件。

    启动时调用一次即可；运行中切换主题走 `toggle_theme()`。字体和静态 app
    QSS 只在首次调用时设置；强调色只在首次启动或显式传入偏好时更新，后续不带
    颜色参数的调用会保留当前选择。
    """
    global _bootstrapped
    first_bootstrap = not _bootstrapped
    if first_bootstrap:
        font = QFont("Microsoft YaHei UI", 9)
        try:
            font.setHintingPreference(QFont.PreferNoHinting)
        except Exception:
            pass
        app.setFont(font)
        # QToolTip 没有 parent，拿不到窗口级样式表，所以几何与边框留在 app 级
        # 静态 QSS 里（永不重设），颜色走 palette()，主题切换时只改调色板。
        app.setStyleSheet(TOOLTIP_QSS)
        _bootstrapped = True

    # 先订阅：setTheme 触发的 qconfig.themeChanged 要能被下面的回调接住。
    _ensure_subscribed(app)
    if _swiss_polish_filter is None:
        _install_swiss_widget_styles(app)

    # The initial preference is restored before the first theme paint. Later calls
    # without an explicit preference keep the selected accent unchanged.
    if accent_color is not None:
        set_fluent_accent_color(accent_color)
    elif first_bootstrap:
        set_fluent_accent_color(get_accent_color())
    if font_bold is not None:
        set_font_bold(app, font_bold)

    before = _refresh_epoch
    # lazy=True：不可见控件先标脏，等它下次 paint 再重刷。本应用 6 个页面全部
    # 预建，388 个已注册控件里同一时刻只有约 20 个可见。
    with _defer_widget_collection():
        setTheme(theme, lazy=True)
    if _refresh_epoch == before:
        # 目标主题与当前一致时 qconfig 不会发 themeChanged，这里补一次。
        _refresh_theme_dependent_styles()


def toggle_theme() -> None:
    """在浅色与深色之间切换。

    只做 setTheme 这一件事：窗口级 QSS、tooltip 调色板与 theme_changed 广播
    全部由 qconfig.themeChanged 回调统一驱动，避免同一份工作跑两遍。
    """
    with _defer_widget_collection():
        setTheme(Theme.LIGHT if _is_dark() else Theme.DARK, lazy=True)


def set_fluent_theme(theme: Theme) -> None:
    """Set an explicit Fluent theme preference through the shared refresh chain."""
    with _defer_widget_collection():
        setTheme(theme, lazy=True)


def set_fluent_accent_color(color: object) -> bool:
    """Change the shared accent and refresh dependent widgets once."""
    normalized = normalize_accent_color(color)
    changed = normalized != get_accent_color()
    set_accent_color(normalized)
    if not changed and not _sync_fluent_accent_color():
        return False
    _refresh_theme_dependent_styles()
    return True


def _sync_fluent_accent_color() -> bool:
    """Keep Fluent's shared color aligned with the active appearance."""
    accent = swiss_colors().accent
    try:
        configured = qconfig.get(qconfig.themeColor).name().lower()
    except Exception:
        configured = ""
    if configured == accent:
        return False
    with _defer_widget_collection():
        setThemeColor(accent, lazy=True)
    return True


def apply_local_qss(widget: QWidget) -> None:
    """给一个顶层窗口挂上原生控件兜底 QSS。

    刻意不挂在 QApplication 上：改 app 级样式表会作废全局样式缓存并对全部控件
    做一次 unpolish/repolish，实测约 0.5s 且与 QSS 内容长短无关；挂在窗口上只
    在该子树内级联，实测约 0.09s。以 MainWindow 为 parent 的对话框会正常继承。
    """
    qss = current_local_qss(widget)
    if widget.styleSheet() != qss:
        widget.setStyleSheet(qss)
    widget.setProperty("_swissLocalQss", qss)


def reapply_local_qss(app: QApplication | None = None) -> None:
    """根据当前主题重新应用原生控件兜底 QSS（兼容旧调用点）。"""
    _refresh_theme_dependent_styles()


def current_local_qss(widget: QWidget | None = None) -> str:
    """返回与当前主题匹配的原生控件兜底 QSS。"""
    return _build_local_qss(
        _is_dark(), acrylic=bool(widget is not None and widget.property("_vrfAcrylicActive")),
        background=has_background(widget), widget=widget,
    )


def refresh_background_styles(window: QWidget) -> None:
    """Refresh only this window's surfaces, without theme or model signals."""
    if sip.isdeleted(window):
        return
    state = _widget_style_state(window)
    if _background_style_states.get(window) == state:
        return
    _background_style_states[window] = state
    managed = window.property("_swissLocalQss")
    if not window.styleSheet() or window.styleSheet() == managed:
        apply_local_qss(window)
    # Registration happens once at polish. Only visible registered surfaces
    # need QSS now; hidden pages resolve the new state before their first paint.
    for widget in list(_dynamic_style_widgets):
        if (sip.isdeleted(widget) or control_window(widget) is not window
                or not widget.isVisible()):
            continue
        refresh_widget_theme_style(widget)
        widget.update()
    window.update()


def _apply_color_scheme() -> None:
    """让 Qt 的调色板跟应用主题走，而不是跟 Windows 的深浅设置走。

    Qt 6.5 起会读系统「应用模式」，据此给整个应用一套深色或浅色调色板。系统
    深色、应用浅色时 palette(Window) 仍是 #1e1e1e；而 Fluent 的 StackedWidget
    是 rgba(255,255,255,0.5)、SettingCard 也是半透明白，全都叠在这层黑底上，
    于是成了「浅色控件贴黑底」——SettingCardGroup 的大标题那种完全没有卡片
    遮挡的地方，看到的就是纯黑。反过来（系统浅色 + 应用深色）则是一片白。
    QSS 覆盖不到这层：它是 palette，不是样式表。
    """
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    dark = _is_dark()
    colors = swiss_colors(dark)
    palette = QPalette()
    role_colors = {
        QPalette.Window: colors.background,
        QPalette.WindowText: colors.text,
        QPalette.Base: colors.surface,
        QPalette.AlternateBase: colors.hover,
        QPalette.Text: colors.text,
        QPalette.Button: colors.surface,
        QPalette.ButtonText: colors.text,
        QPalette.Highlight: colors.selected,
        QPalette.HighlightedText: colors.text,
        QPalette.PlaceholderText: colors.muted,
        QPalette.ToolTipBase: "#2b2b2b" if dark else "#ffffff",
        QPalette.ToolTipText: "#f0f0f0" if dark else "#1f1f1f",
        QPalette.Light: colors.surface,
        QPalette.Midlight: colors.hover,
        QPalette.Mid: colors.line,
        QPalette.Dark: colors.line,
        QPalette.Shadow: colors.sidebar,
        QPalette.Link: colors.accent_text,
        QPalette.LinkVisited: colors.accent_text,
        QPalette.BrightText: colors.on_accent,
    }
    for group in (QPalette.Active, QPalette.Inactive):
        for role, value in role_colors.items():
            palette.setColor(group, role, QColor(value))

    disabled_colors = dict(role_colors)
    disabled_colors.update(
        {
            QPalette.WindowText: colors.muted,
            QPalette.Text: colors.muted,
            QPalette.Button: colors.hover,
            QPalette.ButtonText: colors.muted,
            QPalette.Highlight: colors.selected,
            QPalette.HighlightedText: colors.muted,
            QPalette.PlaceholderText: colors.muted,
        }
    )
    for role, value in disabled_colors.items():
        palette.setColor(QPalette.Disabled, role, QColor(value))
    app.setPalette(palette)


def _refresh_theme_dependent_styles() -> None:
    """重刷所有随主题变化的样式，并广播 theme_changed。"""
    global _refresh_epoch
    _refresh_epoch += 1
    _sync_fluent_accent_color()
    _apply_color_scheme()
    app = QApplication.instance()
    if isinstance(app, QApplication):
        for window in _themed_roots(app):
            try:
                qss = current_local_qss(window)
                if window.styleSheet() != qss:
                    window.setStyleSheet(qss)
                window.setProperty("_swissLocalQss", qss)
            except RuntimeError:
                continue
        _apply_tooltip_palette()
        for widget in list(_accent_widgets):
            if not sip.isdeleted(widget):
                apply_accent_control_colors(widget)
        # The viewport can cover the entire registered scroll area, making
        # Fluent's visibleRegion check treat a visible editor/table as hidden.
        for widget in list(_dynamic_style_widgets):
            if not sip.isdeleted(widget) and widget.isVisible():
                refresh_widget_theme_style(widget)
    try:
        theme_change_notifier().theme_changed.emit()
    except Exception:
        pass


def _themed_roots(app: QApplication) -> list[QWidget]:
    """挑出该由我们着色的顶层窗口。

    带自有样式表的窗口跳过——那是组件自己的外观，覆盖掉就毁了。
    """
    roots = []
    for widget in app.topLevelWidgets():
        if not widget.isWindow() or widget.windowType() == Qt.Popup:
            # Transient menus have their own dynamic fill. Giving an unpolished
            # native menu a root stylesheet first would make it look like an
            # intentionally custom-styled control and prevent registration.
            continue
        current = widget.styleSheet()
        managed_qss = widget.property("_swissLocalQss")
        if current and current not in (LIGHT_QSS, DARK_QSS) and current != managed_qss:
            continue
        roots.append(widget)
    return roots


def _apply_tooltip_palette() -> None:
    """QToolTip 的主题色走调色板：静态 app QSS 用 palette() 引用这些角色。"""
    dark = _is_dark()
    try:
        palette = QToolTip.palette()
        palette.setColor(QPalette.ToolTipBase, QColor("#2b2b2b" if dark else "#ffffff"))
        palette.setColor(QPalette.ToolTipText, QColor("#f0f0f0" if dark else "#1f1f1f"))
        palette.setColor(QPalette.Mid, QColor("#5a5a5a" if dark else "#cfcfcf"))
        QToolTip.setPalette(palette)
    except Exception:
        pass


def _is_dark() -> bool:
    try:
        return isDarkTheme()
    except Exception:
        return False


def default_text_color() -> str:
    return swiss_colors().text


def table_selection_background_color() -> str:
    return swiss_colors().selected


def table_selection_text_color() -> str:
    return swiss_colors().text


def _button_fill(
    dark: bool, *, hover: bool = False, widget: QWidget | None = None,
) -> str:
    """Only the sheen's fill follows the window's control or tab opacity."""
    base = control_color(widget, dark, "hover" if hover else "surface")
    top = base.lighter(110) if dark else base.lighter(102)
    bottom = base if dark else base.darker(103)

    def qss(color: QColor) -> str:
        if color.alpha() == 255:
            return color.name()
        return f"rgba({color.red()}, {color.green()}, {color.blue()}, {color.alpha()})"

    return ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
            f"stop:0 {qss(top)}, stop:1 {qss(bottom)})")


def _button_style_qss(dark: bool, *, danger: bool, widget: QWidget | None = None) -> str:
    colors = swiss_colors(dark)
    selector = 'PushButton[danger="true"]' if danger else "PrimaryPushButton"
    foreground, background = (
        (colors.text, colors.danger_soft)
        if danger
        else (colors.on_accent, colors.accent)
    )
    border_color = colors.danger if danger else colors.accent
    fill = apply_control_opacity(widget, background)
    background = fill.name() if fill.alpha() == 255 else qss_color(fill)
    disabled = control_qss_color(widget, dark, "hover")
    return f"""
{selector} {{
    color: {foreground};
    background-color: {background};
    border: 1px solid {border_color};
    border-radius: 8px;
}}
{selector}:hover, {selector}:focus, {selector}:pressed {{
    color: {foreground};
    background-color: {background};
    border: 1px solid {border_color};
}}
{selector}:disabled {{
    color: {colors.muted};
    background-color: {disabled};
    border: 1px solid {colors.line};
}}
"""


def apply_primary_button_style(button: QWidget) -> None:
    """Register a live token-backed style for a primary action."""
    _register_dynamic_style(
        button,
        lambda widget, dark: _button_style_qss(dark, danger=False, widget=widget),
        "_swissPrimaryStyleRegistered",
    )


def apply_danger_button_style(button: QWidget) -> None:
    """Register the fixed-red danger action style."""
    _register_dynamic_style(
        button,
        lambda widget, dark: _button_style_qss(dark, danger=True, widget=widget),
        "_swissDangerStyleRegistered",
    )


def _prepare_heading(label: QLabel) -> None:
    if label.property("swissHeading"):
        return
    label.setProperty("swissHeading", True)
    label.setContentsMargins(10, 3, 10, 3)
    # Fluent's ExpandLayout does not contribute a maximum width. Capping its
    # heading would therefore cap the whole group and squeeze the cards too.
    if not isinstance(label.parentWidget(), SettingCardGroup):
        label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)


def _heading_style_qss(label: QWidget, dark: bool) -> str:
    colors = swiss_colors(dark)
    fill = control_qss_color(label, dark) if has_background(label) else "transparent"
    border = colors.line if has_background(label) else "transparent"
    return f'''QLabel[swissHeading=true] {{
        color: {colors.text}; background: {fill};
        border: 1px solid {border}; border-radius: 8px;
    }}'''


def apply_page_title_style(label: QLabel) -> None:
    """Give standalone page headings a shared, independently adjustable fill."""
    _prepare_heading(label)
    font = QFont(label.font())
    font.setPixelSize(PAGE_TITLE_PIXEL_SIZE)
    font.setWeight(QFont.DemiBold)
    label.setFont(font)
    _register_dynamic_style(label, _heading_style_qss, "_swissStyleRegistered")


def _fluent_widget_class(widget: QWidget) -> str | None:
    for cls in type(widget).__mro__:
        if cls.__module__.startswith("qfluentwidgets"):
            return widget.metaObject().className()
    return None


def _widget_style_builder(
    widget: QWidget,
) -> Callable[[QWidget, bool], str] | None:
    if isinstance(widget, QHeaderView) or widget.property("_swissPreviewStyleRegistered"):
        # Headers inherit their view's rules; the subtitle table owns its
        # specialized per-column/delegate appearance.
        return None
    if isinstance(widget, QLabel):
        parent = widget.parentWidget()
        if (widget.property("swissHeading") or
                isinstance(parent, SettingCardGroup) and parent.titleLabel is widget):
            _prepare_heading(widget)
            return _heading_style_qss
    if isinstance(widget, SettingCard):
        def setting_card_style(_card: QWidget, dark: bool) -> str:
            colors = swiss_colors(dark)
            # Only the card's immediate native labels receive these defaults.
            # Embedded buttons and their labels keep their own semantic colors.
            return f'''SettingCard > QLabel {{
                color: {colors.text}; background: transparent;
            }}
            SettingCard > QLabel#contentLabel {{ color: {colors.muted}; }}'''
        return setting_card_style
    if isinstance(widget, QFrame) and widget.property("swissCard"):
        # Resolve per frame, so an inherited main-window stylesheet never makes
        # an unmarked dialog or popup translucent.
        def card_style(frame: QWidget, dark: bool) -> str:
            colors = swiss_colors(dark)
            return f'''QFrame[swissCard=true] {{
                background-color: {surface_qss_color(frame, dark)};
                color: {colors.text}; border: 1px solid {colors.line}; border-radius: 10px;
            }}'''
        return card_style
    class_name = _fluent_widget_class(widget)
    native = class_name is None
    if native and isinstance(widget, (
        QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox, QPushButton, QToolButton,
        QAbstractItemView, QMenu,
    )):
        # Native controls with their own QSS (such as accent swatches) own
        # their appearance; registration must not discard that stylesheet.
        if base_font_stylesheet(widget) and not widget.property("_swissStyleRegistered"):
            return None
        class_name = widget.metaObject().className()
    if not class_name:
        return None

    # These controls carry intentional button semantics and already receive a
    # paired custom stylesheet through the public helpers above.
    if class_name in {"PrimaryPushButton", "TransparentPushButton", "TransparentToolButton"}:
        return None
    if bool(widget.property("danger")):
        return None

    if (native and isinstance(widget, QLineEdit)
            and isinstance(widget.parentWidget(), (QAbstractSpinBox, QComboBox))):
        role = "inner_editor"
    elif class_name == "PivotItem":
        role = "tab"
    elif class_name == "SpinButton":
        role = "spin_button"
    elif isinstance(widget, QLineEdit):
        role = "line_edit"
    elif isinstance(widget, (QTextEdit, QPlainTextEdit)):
        role = "text_edit"
    elif isinstance(widget, QAbstractSpinBox):
        role = "spin_box"
    elif isinstance(widget, RoundMenu):
        # ComboBoxMenu is a transparent shadow wrapper, not a combo control.
        role = "menu_container"
    elif isinstance(widget, MenuActionListWidget):
        role = "menu_list"
    elif isinstance(widget, QComboBox) or "ComboBox" in class_name:
        role = "combo"
    elif isinstance(widget, QAbstractItemView):
        role = "item_view"
    elif "Menu" in class_name:
        role = "menu"
    elif isinstance(widget, (QPushButton, QToolButton)):
        role = "button"
    elif "ListView" in class_name or "ListWidget" in class_name:
        role = "list"
    else:
        return None

    def build(_widget: QWidget, dark: bool) -> str:
        colors = swiss_colors(dark)
        selector = "." + class_name if native else class_name
        fill = control_qss_color(_widget, dark)
        hover = control_qss_color(_widget, dark, "hover")
        selected = control_qss_color(_widget, dark, "selected")
        if role == "menu_container":
            return f"{selector} {{ background: transparent; border: none; }}"
        if role == "menu_list":
            return f"""
{selector}, {selector}[transparent=true] {{
    color: {colors.text}; background: {fill};
    border: 1px solid {colors.line}; border-radius: 8px;
    outline: none;
}}
{selector} > QWidget#qt_scrollarea_viewport {{ background: transparent; }}
{selector}::item {{
    color: {colors.text}; background: transparent;
    border: none; border-radius: 5px;
}}
{selector}::item:hover {{ color: {colors.text}; background: {hover}; }}
{selector}::item:selected, {selector}::item:selected:hover,
{selector}::item:selected:active, {selector}::item:selected:!active,
{selector}::item:pressed {{ color: {colors.text}; background: {selected}; }}
{selector}::item:disabled, {selector}::item:disabled:hover {{
    color: {colors.muted}; background: transparent;
}}
"""
        if role == "inner_editor":
            # The outer spin/combo owns the fill; never composite it twice.
            return f"""
{selector}, {selector}:hover, {selector}:focus, {selector}:disabled {{
    background: transparent; border: none; color: {colors.text};
    selection-background-color: {colors.selected}; selection-color: {colors.text};
}}
{selector}:disabled {{ color: {colors.muted}; }}
"""
        if role == "line_edit":
            set_focused_border = getattr(_widget, "setCustomFocusedBorderColor", None)
            if callable(set_focused_border):
                light_border = QColor(swiss_colors(False).accent)
                dark_border = QColor(swiss_colors(True).accent)
                if (
                    getattr(_widget, "lightFocusedBorderColor", None) != light_border
                    or getattr(_widget, "darkFocusedBorderColor", None) != dark_border
                ):
                    # Fluent paints this focus line itself rather than through QSS.
                    set_focused_border(light_border, dark_border)
        if role in {"line_edit", "text_edit", "spin_box", "combo", "list", "item_view"}:
            background = fill
            in_surface = False
            if role in {"list", "item_view"}:
                parent = _widget.parentWidget()
                while parent is not None and parent is not _widget.window():
                    if parent.property("swissSurface"):
                        # The workspace surface paints this fill and its dividers.
                        in_surface = True
                        break
                    parent = parent.parentWidget()
            if in_surface:
                background = "transparent"
            elif role in {"list", "item_view"}:
                background = surface_qss_color(_widget, dark)
                if _widget.window().windowType() == Qt.Popup:
                    background = fill
                elif has_background(_widget):
                    selected = surface_qss_color(_widget, dark, "selected")
                    hover = surface_qss_color(_widget, dark, "hover")
                    parent = _widget.parentWidget()
                    while parent is not None and parent is not _widget.window():
                        if (parent.property("swissCard") or parent.property("swissSurface")
                                or isinstance(parent, (SettingCard, CardWidget))):
                            # The containing card already supplies this surface.
                            background = "transparent"
                            break
                        parent = parent.parentWidget()
            color = colors.text
            selection_background = selected
            selection_color = colors.text
            # Pane lists draw the focus ring on their current row
            # (paint_pane_row_background); a second outline around the
            # whole list would double it.
            focus_border = (
                "none" if in_surface and _widget.objectName() in PANE_ROW_LIST_NAMES
                else f"1px solid {colors.accent}"
            )
            body = f"""
{selector} {{
    color: {color};
    background-color: {background};
    border: {"none" if in_surface else f"1px solid {colors.line}"};
    border-radius: 3px;
    selection-background-color: {selection_background};
    selection-color: {selection_color};
}}
{selector}:hover {{ background-color: {background}; }}
{selector}:focus {{ background-color: {background}; border: {focus_border}; }}
{selector}:disabled {{
    color: {colors.muted};
    background-color: {hover};
    border-color: {colors.line};
}}
"""
            if role in {"line_edit", "spin_box"}:
                # Fluent's dark focus rules include a transparent property and
                # otherwise outrank the ordinary :focus selector above.
                body += f"""
{selector}[transparent=true]:focus, {selector}[transparent=false]:focus {{
    color: {colors.text}; background: {background}; border: 1px solid {colors.accent};
}}
"""
            if role == "combo":
                body += f"""
{selector} QAbstractItemView {{
    color: {colors.text};
    background-color: {fill};
    selection-color: {colors.text};
    selection-background-color: {selected};
    border: 1px solid {colors.line};
}}
{selector} QAbstractItemView::item:selected {{
    color: {colors.text};
    background-color: {selected};
}}
"""
            if role in {"list", "item_view"}:
                body += "QListWidget#translationDocumentList, QListWidget#translationTaskList { border: none; padding: 0px; }\n"
                body += "QListWidget#translationTaskList::item { padding: 0px; }\n"
                body += f"""
{selector} > QWidget#qt_scrollarea_viewport {{ background: transparent; }}
{selector}::item:selected {{ color: {colors.text}; background: {selected}; }}
{selector}::item:hover:!selected {{ color: {colors.text}; background: {hover}; }}
{selector} QHeaderView {{ background: transparent; border: none; }}
{selector} QHeaderView::section {{
    color: {colors.text}; background: transparent;
    border: none; border-bottom: 1px solid {colors.line}; padding: 8px;
}}
{selector} QTableCornerButton::section {{ background: transparent; border: none; }}
"""
            if role == "combo":
                body += f"{selector}:pressed {{ color: {colors.text}; background-color: {selected}; }}\n"
            return body
        if role == "menu":
            return f"""
{selector} {{
    color: {colors.text};
    background-color: {fill};
    border: 1px solid {colors.line};
    border-radius: 3px;
}}
{selector}::item {{
    color: {colors.text};
    background-color: transparent;
    padding: 6px 24px;
    border-radius: 3px;
}}
{selector}::item:selected {{
    color: {colors.text}; background-color: {selected};
}}
{selector}::item:disabled {{ color: {colors.muted}; }}
"""
        if role in {"button", "tab", "spin_button"}:
            tab = role == "tab"
            normal_fill = "transparent" if role == "spin_button" else _button_fill(dark, widget=_widget)
            hover_fill = _button_fill(dark, hover=True, widget=_widget)
            body = f"""
{selector} {{
    color: {colors.text};
    background: {normal_fill};
    border: 1px solid {colors.line};
    border-radius: 8px;
}}
{selector}:hover, {selector}:focus {{
    color: {colors.text};
    background: {hover_fill};
    border-color: {colors.accent};
}}
{selector}:pressed, {selector}:checked {{
    color: {colors.text};
    background: {selected};
    border-color: {colors.accent};
}}
{selector}:disabled {{
    color: {colors.muted};
    background-color: {hover};
    border-color: {colors.line};
}}
"""
            if tab:
                body += f"""
{selector}[isSelected=true], {selector}[isSelected=true]:hover,
{selector}[isSelected=true]:pressed, {selector}[isSelected=false]:pressed {{
    color: {colors.text}; background: {selected};
}}
{selector}[isSelected=true]:disabled {{ color: {colors.muted}; background: {hover}; }}
"""
            return body
        return ""

    return build


def _widget_style_pair(widget: QWidget) -> tuple[str, str] | None:
    """Keep the legacy inspection helper while styles are generated dynamically."""
    builder = _widget_style_builder(widget)
    if builder is None:
        return None
    return builder(widget, False), builder(widget, True)


class _SwissPolishFilter(QObject):
    """Register theme-paired overrides on Fluent widgets as they are polished."""

    def __init__(self, parent=None):
        super().__init__(parent)
        from gui.popup_frost import PopupFrost
        self._popup_frost = PopupFrost()

    def eventFilter(self, watched, event) -> bool:
        if not isinstance(watched, QWidget):
            return False
        if sip.isdeleted(watched):
            return True
        # A child wrapper alone does not keep its Python-owned top-level alive.
        # Retain that owner through style generation and any nested Qt events.
        _window_owner = watched.window()
        event_type = event.type()
        if event_type in (QEvent.Hide, QEvent.Show) and watched is _window_owner:
            self._popup_frost.discard(watched)
        if event_type in (QEvent.Show, QEvent.Paint):
            parent = watched.parentWidget()
            if isinstance(parent, QAbstractScrollArea) and watched is parent.viewport():
                # Headers also paint through viewports; refresh the table's
                # inherited section rules before the header's first paint.
                if isinstance(parent, QHeaderView) and isinstance(parent.parentWidget(), QAbstractItemView):
                    refresh_widget_theme_style(parent.parentWidget())
                refresh_widget_theme_style(parent)
            if sip.isdeleted(watched):
                return True
            if watched in _dynamic_style_widgets or watched.property("dirty-qss"):
                refresh_widget_theme_style(watched)
            if sip.isdeleted(watched):
                return True
            if event_type == QEvent.Paint:
                if self._popup_frost.paint(watched, event):
                    return True
        if event.type() == QEvent.Paint and isinstance(watched, (SettingCard, CardWidget)):
            # These Fluent classes paint their own fill, bypassing QSS entirely.
            # Consume just the card's paint event; Qt still paints its children.
            role = "surface"
            if isinstance(watched, CardWidget) and watched.isClickEnabled():
                if watched.isPressed:
                    role = "selected"
                elif watched.isHover:
                    role = "hover"
            painter = QPainter(watched)
            painter.setRenderHint(QPainter.Antialiasing)
            colors = swiss_colors()
            if _inside_workspace_surface(watched):
                # The workspace surface already applies the surface opacity once;
                # rows on it only show their outline and pointer feedback.
                painter.setBrush(
                    control_color(watched, role=role)
                    if role != "surface" else QColor(Qt.transparent)
                )
                painter.setPen(QPen(QColor(surface_row_line_color(isDarkTheme())), 1))
                painter.drawRoundedRect(QRectF(watched.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
                painter.end()
                return True
            painter.setBrush(surface_color(watched, role=role))
            rim = QLinearGradient(0, 0, 0, watched.height())
            rim.setColorAt(0, QColor(colors.line).lighter(125))
            rim.setColorAt(0.4, QColor(colors.line))
            rim.setColorAt(1, QColor(colors.line))
            painter.setPen(QPen(rim, 1))
            painter.drawRoundedRect(QRectF(watched.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
            painter.end()
            return True
        if event.type() != QEvent.Polish:
            return False
        if watched.property("_swissPolishGuard"):
            return False
        watched.setProperty("_swissPolishGuard", True)
        try:
            # Public color/radius setters may repolish synchronously too, so the
            # guard must cover them as well as stylesheet registration.
            if apply_accent_control_colors(watched):
                _accent_widgets.add(watched)
            if sip.isdeleted(watched):
                return True
            _apply_swiss_card_radius(watched)
            if sip.isdeleted(watched):
                return True
            if not watched.property("_swissStyleRegistered"):
                builder = _widget_style_builder(watched)
                if builder is not None:
                    _register_dynamic_style(
                        watched,
                        builder,
                        "_swissStyleRegistered",
                    )
        except Exception:
            pass
        finally:
            if not sip.isdeleted(watched):
                watched.setProperty("_swissPolishGuard", False)
        return sip.isdeleted(watched)


def _inside_workspace_surface(widget: QWidget) -> bool:
    """True when ``widget`` sits on a ``WorkspaceSurface`` (gui/components/workspace_shell.py)."""
    parent = widget.parentWidget()
    window = widget.window()
    while parent is not None and parent is not window:
        if parent.property("swissSurface"):
            return True
        parent = parent.parentWidget()
    return False


def _apply_swiss_card_radius(widget: QWidget) -> None:
    if widget.metaObject().className() != "SimpleCardWidget":
        return
    if widget.property("_swissCardRadiusApplied"):
        return
    setter = getattr(widget, "setBorderRadius", None)
    if callable(setter):
        try:
            setter(10)
            widget.setProperty("_swissCardRadiusApplied", True)
        except (RuntimeError, TypeError):
            pass


def _install_swiss_widget_styles(app: QApplication) -> None:
    global _swiss_polish_filter
    if _swiss_polish_filter is None:
        _swiss_polish_filter = _SwissPolishFilter(app)
        app.installEventFilter(_swiss_polish_filter)
    for widget in app.allWidgets():
        # A prior style callback can destroy another widget in this snapshot.
        if sip.isdeleted(widget):
            continue
        if apply_accent_control_colors(widget):
            _accent_widgets.add(widget)
        if sip.isdeleted(widget):
            continue
        _apply_swiss_card_radius(widget)
        if sip.isdeleted(widget):
            continue
        builder = _widget_style_builder(widget)
        if builder is None or widget.property("_swissStyleRegistered"):
            continue
        widget.setProperty("_swissPolishGuard", True)
        try:
            _register_dynamic_style(
                widget,
                builder,
                "_swissStyleRegistered",
            )
        except Exception:
            pass
        finally:
            if not sip.isdeleted(widget):
                widget.setProperty("_swissPolishGuard", False)


def _ensure_subscribed(app: QApplication) -> None:
    global _subscribed
    if _subscribed:
        return
    try:
        qconfig.themeChanged.connect(_on_qconfig_theme_changed)
        _subscribed = True
    except Exception:
        pass


def _on_qconfig_theme_changed(_value=None) -> None:
    _refresh_theme_dependent_styles()


# 唯一保留在 QApplication 级的样式表：只含与主题无关的几何，颜色用 palette()
# 间接引用，所以设一次之后永不需要重设（重设一次就是 ~0.5s 全应用 repolish）。
TOOLTIP_QSS = """
QToolTip {
    color: palette(tooltiptext);
    background-color: palette(tooltipbase);
    border: 1px solid palette(mid);
    border-radius: 4px;
    padding: 4px 8px;
}
"""

def _build_local_qss(
    dark: bool, *, acrylic: bool = False, background: bool = False,
    widget: QWidget | None = None,
) -> str:
    colors = swiss_colors(dark)
    qss = """
QDialog, QMessageBox {
    background-color: @BACKGROUND@;
    color: @TEXT@;
}

QMenu {
    color: @TEXT@;
    background-color: @SURFACE@;
    border: 1px solid @LINE@;
    padding: 4px;
}
QMenu::item { padding: 6px 24px; border-radius: 3px; }
QMenu::item:selected { background-color: @SELECTED@; color: @TEXT@; }
QMenu::item:disabled { color: @MUTED@; }

QGroupBox {
    color: @TEXT@;
    background: transparent;
    border: 1px solid @LINE@;
    border-radius: 3px;
    margin-top: 12px;
    padding: 12px 8px 8px 8px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 4px;
    background-color: @BACKGROUND@;
    color: @TEXT@;
}
QTabWidget::pane { background: @SURFACE@; border: 1px solid @LINE@; border-radius: 3px; top: -1px; }
QTabBar::tab {
    background: @SIDEBAR@;
    color: @TEXT@;
    border: 1px solid @LINE@;
    border-bottom: none;
    padding: 7px 14px;
    margin-right: 2px;
    border-top-left-radius: 3px;
    border-top-right-radius: 3px;
}
QTabBar::tab:selected { background: @SURFACE@; color: @TEXT@; }
QTabBar::tab:hover:!selected { background: @HOVER@; }

QWidget#mainShellContainer, QWidget#swissPageContainer,
QWidget#previewHeader,
QFrame#previewHeader, QWidget#workspacePreviewHeader,
QFrame#workspacePreviewHeader {
    background-color: @BACKGROUND@;
}
QFrame[swissCard=true] {
    background-color: @SURFACE@;
    color: @TEXT@;
    border: 1px solid @LINE@;
    border-radius: 3px;
}
QDialog QFrame[swissCard=true] { background-color: @SURFACE@; }
QWidget#translationWorkspaceInterface,
QWidget#batchQueueInterface,
QWidget#whisperTranscribeInterface,
QWidget#onlineVideoInterface,
QWidget#videoSubmissionInterface,
QWidget#videoFormInterface,
QWidget#translationStrategyInterface,
QWidget#outputSettingsInterface {
    background-color: transparent;
}
QFrame#whisperSubpageDivider { background-color: @LINE@; }
QSplitter#workspaceSplitter::handle:vertical {
    background-color: transparent;
    border-top: 1px solid @LINE@;
}
QSplitter#workspaceSplitter::handle:vertical:hover { border-top: 1px solid @ACCENT@; }
/* Every left pane / content splitter on a WorkspaceSurface (translation,
   speech, online video, submission) draws the same 1 px divider. */
QFrame[swissSurface=true] QSplitter::handle:horizontal {
    background-color: transparent;
    border-left: 1px solid @LINE@;
}
QFrame[swissSurface=true] QSplitter::handle:horizontal:hover { border-left: 1px solid @ACCENT@; }

QWidget#translationWorkspaceInterface QScrollArea,
QWidget#translationWorkspaceInterface QScrollArea > QWidget#qt_scrollarea_viewport,
QWidget#translationWorkspaceInterface QScrollArea > QWidget#qt_scrollarea_viewport > QWidget,
QWidget#whisperTranscribeInterface QScrollArea,
QWidget#whisperTranscribeInterface QScrollArea > QWidget#qt_scrollarea_viewport,
QWidget#whisperTranscribeInterface QScrollArea > QWidget#qt_scrollarea_viewport > QWidget,
QWidget#onlineVideoInterface QScrollArea,
QWidget#onlineVideoInterface QScrollArea > QWidget#qt_scrollarea_viewport,
QWidget#onlineVideoInterface QScrollArea > QWidget#qt_scrollarea_viewport > QWidget,
QWidget#videoSubmissionInterface QScrollArea,
QWidget#videoSubmissionInterface QScrollArea > QWidget#qt_scrollarea_viewport,
QWidget#videoSubmissionInterface QScrollArea > QWidget#qt_scrollarea_viewport > QWidget,
QWidget#videoFormInterface QScrollArea,
QWidget#videoFormInterface QScrollArea > QWidget#qt_scrollarea_viewport,
QWidget#videoFormInterface QScrollArea > QWidget#qt_scrollarea_viewport > QWidget,
QWidget#settingsInterface QScrollArea,
QWidget#settingsInterface QScrollArea > QWidget#qt_scrollarea_viewport,
QWidget#settingsInterface QScrollArea > QWidget#qt_scrollarea_viewport > QWidget,
QDialog QScrollArea,
QDialog QScrollArea > QWidget#qt_scrollarea_viewport,
QDialog QScrollArea > QWidget#qt_scrollarea_viewport > QWidget {
    background-color: transparent;
    border: none;
}

QLabel { color: @TEXT@; background: transparent; }
QLabel[muted=true],
QLabel[brandCaption=true] { color: @MUTED@; }
QLabel[muted=true] { font-size: 12px; }
QLabel[brandName=true] { color: @TEXT@; }
QLabel[brandCaption=true] { font-size: 10px; }

/* The dot-prefixed table selector intentionally excludes Fluent TableView subclasses. */
QListWidget, .QTableView, QTableWidget, QPlainTextEdit, QTextEdit {
    background: @SURFACE@;
    alternate-background-color: @HOVER@;
    color: @TEXT@;
    border: 1px solid @LINE@;
    border-radius: 3px;
    gridline-color: @LINE@;
    selection-background-color: @SELECTED@;
    selection-color: @TEXT@;
}
QPlainTextEdit:read-only, QTextEdit:read-only { color: @TEXT@; }
QTableWidget QLineEdit, QAbstractItemView QLineEdit {
    background: @SURFACE@;
    color: @TEXT@;
    border: 1px solid @ACCENT@;
    border-radius: 3px;
    selection-background-color: @SELECTED@;
    selection-color: @TEXT@;
}
.QTableView::item, QTableWidget::item, QListWidget::item { color: @TEXT@; padding: 6px; }
.QTableView::item:selected, QTableWidget::item:selected, QListWidget::item:selected {
    background: @SELECTED@; color: @TEXT@;
}
QAbstractItemView::item:hover:!selected { background-color: @HOVER@; color: @TEXT@; }
QListWidget:disabled, .QTableView:disabled, QTableWidget:disabled,
.QTextEdit:disabled, .QPlainTextEdit:disabled {
    color: @MUTED@; background-color: @HOVER@;
}

QHeaderView { background: @SURFACE@; border: none; }
QHeaderView::section {
    background: @SIDEBAR@;
    color: @TEXT@;
    border: none;
    border-bottom: 1px solid @LINE@;
    padding: 8px;
    font-weight: 600;
}
QTableCornerButton::section { background: @SIDEBAR@; border: none; border-bottom: 1px solid @LINE@; }
QTableView#translationPreviewTable QHeaderView,
QTableView#translationPreviewTable QHeaderView::section { background: transparent; }
QTableView#translationPreviewTable QHeaderView::section { color: @MUTED@; font-weight: 600; }

.QLineEdit, .QComboBox, .QAbstractSpinBox {
    color: @TEXT@;
    background: @SURFACE@;
    border: 1px solid @LINE@;
    border-radius: 3px;
    selection-background-color: @SELECTED@;
    selection-color: @TEXT@;
}
.QLineEdit:focus, .QComboBox:focus, .QAbstractSpinBox:focus { border-color: @ACCENT@; }
.QLineEdit:disabled, .QComboBox:disabled, .QAbstractSpinBox:disabled {
    color: @MUTED@; background: @HOVER@; border-color: @LINE@;
}
.QComboBox QAbstractItemView, .QComboBox QAbstractItemView::item {
    color: @TEXT@; background: @SURFACE@; selection-color: @TEXT@;
    selection-background-color: @SELECTED@; border: 1px solid @LINE@;
}
.QPushButton, .QToolButton {
    color: @TEXT@; background: @BUTTON@; border: 1px solid @LINE@; border-radius: 8px;
    padding: 4px 10px;
}
.QPushButton:hover, .QPushButton:focus, .QToolButton:hover, .QToolButton:focus {
    color: @TEXT@; background: @BUTTON_HOVER@; border-color: @ACCENT@;
}
.QPushButton:pressed, .QPushButton:checked, .QToolButton:pressed, .QToolButton:checked {
    color: @TEXT@; background: @SELECTED@; border-color: @ACCENT@;
}
.QPushButton:disabled, .QToolButton:disabled {
    color: @MUTED@; background: @HOVER@; border-color: @LINE@;
}

QScrollBar:vertical { width: 12px; background: transparent; margin: 3px; }
QScrollBar::handle:vertical { min-height: 28px; border-radius: 3px; background: @LINE@; }
QScrollBar::handle:vertical:hover { background: @MUTED@; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { height: 0; background: transparent; }
QScrollBar:horizontal { height: 12px; background: transparent; margin: 3px; }
QScrollBar::handle:horizontal { min-width: 28px; border-radius: 3px; background: @LINE@; }
QScrollBar::handle:horizontal:hover { background: @MUTED@; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { width: 0; background: transparent; }
"""
    if acrylic or background:
        # Only named main-window carriers expose the backdrop. Dialogs and
        # interactive surfaces keep their ordinary opaque theme colors.
        carrier_qss = """
QMainWindow[_vrfAcrylicActive=true] QWidget#mainShellContainer,
QMainWindow[_vrfAcrylicActive=true] QWidget#swissPageContainer,
QMainWindow[_vrfAcrylicActive=true] QWidget#previewHeader,
QMainWindow[_vrfAcrylicActive=true] QFrame#previewHeader,
QMainWindow[_vrfAcrylicActive=true] QWidget#workspacePreviewHeader,
QMainWindow[_vrfAcrylicActive=true] QFrame#workspacePreviewHeader,
QMainWindow[_vrfAcrylicActive=true] QWidget#settingsInterface {
    background-color: transparent;
}
"""
        if background:
            carrier_qss = carrier_qss.replace("QMainWindow[_vrfAcrylicActive=true]", "QWidget[_vrfBackgroundActive=true]")
        qss += carrier_qss
    return (
        qss.replace("@BACKGROUND@", colors.background)
        .replace("@BUTTON@", _button_fill(dark))
        .replace("@BUTTON_HOVER@", _button_fill(dark, hover=True))
        .replace("@SURFACE@", colors.surface)
        .replace("@SIDEBAR@", colors.sidebar)
        .replace("@TEXT@", colors.text)
        .replace("@MUTED@", colors.muted)
        .replace("@LINE@", colors.line)
        .replace("@HOVER@", colors.hover)
        .replace("@SELECTED@", colors.selected)
        .replace("@ACCENT@", colors.accent)
    )


LIGHT_QSS = _build_local_qss(False)
DARK_QSS = _build_local_qss(True)
