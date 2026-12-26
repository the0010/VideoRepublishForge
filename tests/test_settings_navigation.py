"""Settings navigation: two-level collapsible list, selection indicator and motion.

Logic and painting checks run on stand-alone widgets that are never shown, so
they stay in the parallel lane.  Anything that needs a real window, animation
timing or a global theme switch is marked ``serial``.  Animation checks pause
the Qt animation and set its clock, so they do not depend on wall time.
"""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QAbstractAnimation, QPoint, Qt
from PyQt5.QtWidgets import QApplication
from qfluentwidgets import Theme

from gui.components.settings_navigation import SettingsNavigation
from gui.design_tokens import (
    SETTINGS_NAV_HEADER_FONT_SIZE,
    SETTINGS_NAV_HEADER_HEIGHT,
    SETTINGS_NAV_ROW_FONT_SIZE,
    SETTINGS_NAV_ROW_HEIGHT,
)
from tests.test_window_backdrop_ui import backdrop_ui  # noqa: F401  原生外观桩


def _navigation(qtbot):
    navigation = SettingsNavigation()
    qtbot.addWidget(navigation)
    navigation.add_group("翻译")
    navigation.add_route("api", "模型与接口")
    navigation.add_route("translate", "翻译请求")
    navigation.add_group("应用", expanded=False)
    navigation.add_route("appearance", "外观")
    return navigation


def _tall_navigation(qtbot, *, show: bool, height: int = 360):
    """Three categories: 3 routes open, then 5 and 3 collapsed."""
    navigation = SettingsNavigation()
    qtbot.addWidget(navigation)
    for number, (count, expanded) in enumerate(((3, True), (5, False), (3, False)), start=1):
        navigation.add_group(f"分类{number}", expanded=expanded)
        for index in range(count):
            navigation.add_route(f"r{number}-{index}", f"设置 {number}-{index}")
    navigation.resize(navigation.width(), height)
    if show:
        navigation.show()
        qtbot.waitExposed(navigation)
        QApplication.processEvents()
    return navigation


def _transition(navigation, title):
    return navigation._by_title[title].body._height_transition


def _scrub(animation, milliseconds):
    animation.pause()
    animation.setCurrentTime(milliseconds)


# ------------------------------------------------------------------ logic


def test_headers_are_not_routes_and_items_are_an_ordered_copy(qtbot):
    navigation = _navigation(qtbot)
    assert navigation.groups() == ["翻译", "应用"]
    items = navigation.items
    assert list(items) == ["api", "translate", "appearance"]
    assert [item.text() for item in items.values()] == ["模型与接口", "翻译请求", "外观"]
    items.clear()
    assert list(navigation.items) == ["api", "translate", "appearance"]
    assert navigation.current_route() == ""
    # 点击分类标题只展开/收起，不选路由、不发信号。
    changes = []
    navigation.routeChanged.connect(changes.append)
    qtbot.mouseClick(navigation.header_widget("应用"), Qt.LeftButton)
    assert changes == [] and navigation.current_route() == ""
    assert navigation.is_group_expanded("应用")
    qtbot.mouseClick(navigation.header_widget("应用"), Qt.LeftButton)
    assert not navigation.is_group_expanded("应用")


def test_route_changes_emit_once_and_unknown_routes_do_nothing(qtbot):
    navigation = _navigation(qtbot)
    changes = []
    navigation.routeChanged.connect(changes.append)
    navigation.set_current_route("api")
    navigation.set_current_route("api")
    navigation.set_current_route("unknown")
    navigation.set_current_route("appearance")
    assert changes == ["api", "appearance"]
    assert navigation.current_route() == "appearance"
    qtbot.mouseClick(navigation.items["api"], Qt.LeftButton)
    qtbot.mouseClick(navigation.items["api"], Qt.LeftButton)
    assert changes == ["api", "appearance", "api"]


def test_group_expansion_state_and_selecting_a_route_expands_its_category(qtbot):
    navigation = _navigation(qtbot)
    assert navigation.is_group_expanded("翻译")
    assert not navigation.is_group_expanded("应用")
    assert not navigation.is_group_expanded("不存在")
    navigation.set_group_expanded("应用", True)
    assert navigation.is_group_expanded("应用")
    navigation.set_group_expanded("应用", False)
    navigation.set_group_expanded("不存在", True)
    assert not navigation.is_group_expanded("应用")
    navigation.set_current_route("appearance")
    assert navigation.is_group_expanded("应用")
    with pytest.raises(ValueError):
        navigation.add_route("api", "重复")
    with pytest.raises(ValueError):
        navigation.add_group("翻译")


def test_move_route_crosses_collapsed_categories_and_stops_at_both_ends(qtbot):
    navigation = _navigation(qtbot)
    assert not navigation.move_route(1)
    navigation.set_current_route("api")
    assert not navigation.move_route(-1)
    assert navigation.move_route(1)
    assert navigation.current_route() == "translate"
    assert not navigation.is_group_expanded("应用")
    assert navigation.move_route(1)
    assert navigation.current_route() == "appearance"
    assert navigation.is_group_expanded("应用")
    assert not navigation.move_route(1)
    assert navigation.current_route() == "appearance"
    assert navigation.move_route(-1)
    assert navigation.current_route() == "translate"


def test_arrow_home_end_enter_and_space_walk_visible_rows(qtbot):
    navigation = _navigation(qtbot)
    view = navigation.focus_widget()
    navigation.set_current_route("api")
    assert navigation.focus_target() == "api"

    def press(key, modifiers=Qt.NoModifier):
        qtbot.keyClick(view, key, modifiers)

    # 路由行上移动焦点即选中；到分类标题只移焦点，页面不变。
    press(Qt.Key_Down)
    assert (navigation.current_route(), navigation.focus_target()) == ("translate", "translate")
    press(Qt.Key_Down)
    assert (navigation.current_route(), navigation.focus_target()) == ("translate", "应用")
    press(Qt.Key_Down)  # 「应用」收起，下面没有可见行
    assert navigation.focus_target() == "应用"
    # Right：收起则展开，已展开则进入第一个子项（并选中）。
    press(Qt.Key_Right)
    assert navigation.is_group_expanded("应用") and navigation.current_route() == "translate"
    press(Qt.Key_Right)
    assert (navigation.current_route(), navigation.focus_target()) == ("appearance", "appearance")
    # Left：子项回到所属标题（不收起）；标题上再按才收起。
    press(Qt.Key_Left)
    assert navigation.focus_target() == "应用" and navigation.is_group_expanded("应用")
    assert navigation.current_route() == "appearance"
    press(Qt.Key_Left)
    assert not navigation.is_group_expanded("应用")
    press(Qt.Key_Left)
    assert not navigation.is_group_expanded("应用")
    # Enter / Space 切换标题。
    press(Qt.Key_Return)
    assert navigation.is_group_expanded("应用")
    press(Qt.Key_Space)
    assert not navigation.is_group_expanded("应用")
    # Home / End 走可见行：首个标题 .. 末尾行。
    press(Qt.Key_Home)
    assert navigation.focus_target() == "翻译"
    press(Qt.Key_Up)
    assert navigation.focus_target() == "翻译"
    press(Qt.Key_End)
    assert navigation.focus_target() == "应用"
    # 带 Ctrl 的组合键留给页面快捷键，不在这里移动焦点。
    press(Qt.Key_Up, Qt.ControlModifier)
    assert navigation.focus_target() == "应用"
    # Enter 在子项上不改变任何东西。
    navigation.set_current_route("translate")
    press(Qt.Key_Return)
    assert navigation.current_route() == "translate"


def test_collapsing_the_category_that_holds_the_focus_moves_it_to_the_header(qtbot):
    navigation = _navigation(qtbot)
    navigation.set_current_route("translate")
    assert navigation.focus_target() == "translate"
    navigation.set_group_expanded("翻译", False)
    assert navigation.focus_target() == "翻译"
    # 选中项在收起的分类里：选择指示落到标题，路由不变。
    assert navigation.current_route() == "translate"
    assert navigation.indicator_row is navigation.header_widget("翻译")
    navigation.set_group_expanded("翻译", True)
    assert navigation.indicator_row is navigation.items["translate"]


def test_level_one_text_is_larger_and_heavier_than_level_two(qtbot, monkeypatch):
    from PyQt5.QtGui import QFont

    navigation = _navigation(qtbot)
    navigation.set_current_route("api")
    header = navigation.header_widget("翻译").text_font(False)
    plain = navigation.items["translate"].text_font(False)
    selected = navigation.items["api"].text_font(True)
    assert header.pixelSize() == SETTINGS_NAV_HEADER_FONT_SIZE
    assert plain.pixelSize() == selected.pixelSize() == SETTINGS_NAV_ROW_FONT_SIZE
    assert header.pixelSize() > plain.pixelSize()
    assert header.weight() > plain.weight()
    assert selected.weight() > plain.weight()
    assert SETTINGS_NAV_HEADER_HEIGHT > SETTINGS_NAV_ROW_HEIGHT
    assert navigation.header_widget("翻译").height() == SETTINGS_NAV_HEADER_HEIGHT
    assert navigation.items["api"].height() == SETTINGS_NAV_ROW_HEIGHT

    # 字体加粗开关：整体更重，但分类标题仍然不轻于任何子项。
    import gui.components.settings_navigation as module

    monkeypatch.setattr(module, "font_bold_enabled", lambda: True)
    bold_header = navigation.header_widget("翻译").text_font(False)
    bold_plain = navigation.items["translate"].text_font(False)
    assert bold_header.weight() == QFont.Bold
    assert bold_plain.weight() > plain.weight()
    assert bold_header.weight() >= navigation.items["api"].text_font(True).weight() > bold_plain.weight()


def _accent_pixels_in(image, rect, accent):
    """Count accent-colored pixels in the left strip of ``rect`` (image coordinates)."""
    hits = 0
    for y in range(int(rect.top()), int(rect.bottom()) + 1):
        for x in range(int(rect.left()), int(rect.left()) + 6):
            if image.pixelColor(x, y).name() == accent.lower():
                hits += 1
    return hits


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_navigation_paints_indicator_and_headers_in_both_themes(qtbot, monkeypatch, theme):
    from gui import design_tokens

    # Local palette selection; no global theme broadcast.
    monkeypatch.setattr(design_tokens, "isDarkTheme", lambda: theme == Theme.DARK)
    navigation = _navigation(qtbot)
    navigation.resize(navigation.width(), 300)
    navigation.set_current_route("api")
    image = navigation.grab().toImage()
    assert not image.isNull()
    accent = design_tokens.swiss_colors().accent
    offset = navigation._content.mapTo(navigation, QPoint(0, 0))
    rect = navigation.visual_rect("api").translated(offset.x(), offset.y())
    assert _accent_pixels_in(image, rect, accent) > 0
    # 另一行没有强调条。
    other = navigation.visual_rect("translate").translated(offset.x(), offset.y())
    assert _accent_pixels_in(image, other, accent) == 0


def test_disabled_rows_are_skipped_by_the_keyboard(qtbot):
    navigation = _navigation(qtbot)
    navigation.items["translate"].setEnabled(False)
    navigation.set_current_route("api")
    qtbot.keyClick(navigation.focus_widget(), Qt.Key_Down)
    assert navigation.focus_target() == "应用"
    assert navigation.current_route() == "api"


# ------------------------------------------------------------ motion (serial)


@pytest.mark.serial
def test_expand_goes_through_intermediate_heights_and_reverses_from_the_current_frame(qtbot):
    navigation = _tall_navigation(qtbot, show=True)
    group = navigation._by_title["分类2"]
    full = 5 * SETTINGS_NAV_ROW_HEIGHT
    assert group.body.isHidden() and group.expansion() == 0.0

    navigation.set_group_expanded("分类2", True)
    transition = _transition(navigation, "分类2")
    assert transition.animation.state() == QAbstractAnimation.Running
    qtbot.waitUntil(lambda: 0 < group.body.height() < full)
    middle = group.body.height()
    assert abs(group.expansion() - middle / full) < 0.01

    # 连续点击：从当前帧反向，不跳到上一个终点。
    navigation.set_group_expanded("分类2", False)
    assert transition.animation.startValue() == middle
    assert transition.animation.endValue() == 0
    assert group.body.height() == middle
    qtbot.waitUntil(group.body.isHidden)
    assert group.expansion() == 0.0

    navigation.set_group_expanded("分类2", True)
    qtbot.waitUntil(lambda: transition.animation.state() == QAbstractAnimation.Stopped)
    qtbot.waitUntil(lambda: group.body.height() == full)
    assert group.expansion() == 1.0 and navigation.is_group_expanded("分类2")


@pytest.mark.serial
def test_indicator_slides_between_rows_and_settles_on_the_selected_row(qtbot):
    navigation = _tall_navigation(qtbot, show=True)
    navigation.set_current_route("r1-0")
    start = navigation.visual_rect("r1-0")
    assert navigation.indicator_rect() == start and not navigation.indicator_animating()

    navigation.set_current_route("r1-2")
    end = navigation.visual_rect("r1-2")
    assert navigation.indicator_animating()
    _scrub(navigation._indicator_anim, 60)
    middle = navigation.indicator_rect()
    assert start.y() < middle.y() < end.y()

    # 中途改选：从屏幕上的这一帧出发，而不是回到起点或跳到上个终点。
    navigation.set_current_route("r1-1")
    assert navigation._indicator_from == middle
    navigation._indicator_anim.setCurrentTime(navigation._indicator_anim.duration())
    qtbot.waitUntil(lambda: not navigation.indicator_animating())
    assert navigation.indicator_rect() == navigation.visual_rect("r1-1")


@pytest.mark.serial
def test_indicator_stays_on_its_row_while_a_category_above_collapses(qtbot):
    navigation = _tall_navigation(qtbot, show=True, height=520)
    navigation.set_group_expanded("分类2", True, animated=False)
    navigation.set_current_route("r2-1")
    qtbot.waitUntil(lambda: not navigation.indicator_animating())
    before = navigation.visual_rect("r2-1").y()

    navigation.set_group_expanded("分类1", False)
    transition = _transition(navigation, "分类1")
    seen = []
    for time in (40, 90, 140, 190):
        _scrub(transition.animation, time)
        QApplication.processEvents()
        seen.append(navigation.visual_rect("r2-1").y())
        # 行随上方分类收起而上移，指示器始终在那一行上。
        assert abs(navigation.indicator_rect().y() - navigation.visual_rect("r2-1").y()) < 0.5
    assert seen == sorted(seen, reverse=True) and seen[-1] < before
    transition.animation.setCurrentTime(transition.animation.duration())
    qtbot.waitUntil(navigation._by_title["分类1"].body.isHidden)
    QApplication.processEvents()
    assert navigation.indicator_rect() == navigation.visual_rect("r2-1")


@pytest.mark.serial
def test_expanding_the_selected_category_slides_the_indicator_back_to_its_row(qtbot):
    navigation = _tall_navigation(qtbot, show=True)
    navigation.set_current_route("r1-2")
    qtbot.waitUntil(lambda: not navigation.indicator_animating())
    navigation.set_group_expanded("分类1", False, animated=False)
    assert navigation.indicator_rect() == navigation.header_rect("分类1")
    navigation.set_group_expanded("分类1", True)
    assert navigation.indicator_row is navigation.items["r1-2"]
    assert navigation.indicator_animating()
    qtbot.waitUntil(lambda: not navigation.indicator_animating())
    qtbot.waitUntil(lambda: navigation.indicator_rect() == navigation.visual_rect("r1-2"))


@pytest.mark.serial
def test_reduced_motion_makes_every_navigation_change_instant(qtbot):
    navigation = _tall_navigation(qtbot, show=True)
    navigation.setProperty("reduceDisclosureMotion", True)
    navigation.set_current_route("r1-0")
    navigation.set_group_expanded("分类2", True)
    group = navigation._by_title["分类2"]
    assert group.body.isVisible() and group.expansion() == 1.0
    transition = _transition(navigation, "分类2")
    assert transition.animation.state() == QAbstractAnimation.Stopped
    navigation.set_current_route("r2-4")
    assert not navigation.indicator_animating()
    assert navigation._scroll_anim.state() == QAbstractAnimation.Stopped
    QApplication.processEvents()
    assert navigation.indicator_rect() == navigation.visual_rect("r2-4")
    navigation.set_group_expanded("分类2", False)
    assert group.body.isHidden() and group.expansion() == 0.0
    assert navigation.indicator_row is navigation.header_widget("分类2")
    assert not navigation.indicator_animating()


@pytest.mark.serial
def test_selecting_a_route_in_a_collapsed_category_expands_and_scrolls_it_into_view(qtbot):
    navigation = _tall_navigation(qtbot, show=True, height=200)
    bar = navigation.focus_widget().verticalScrollBar()
    navigation.set_current_route("r3-2")
    qtbot.waitUntil(lambda: navigation.is_route_visible("r3-2") and navigation.is_group_expanded("分类3"))
    assert bar.value() > 0
    navigation.set_current_route("r1-0")
    qtbot.waitUntil(lambda: bar.value() == 0 and navigation.is_route_visible("r1-0"))


@pytest.mark.serial
def test_shrinking_navigation_keeps_the_current_route_visible(qtbot):
    navigation = SettingsNavigation()
    qtbot.addWidget(navigation)
    navigation.add_group("分类")
    for number in range(18):
        navigation.add_route(str(number), f"设置 {number}")
    navigation.resize(navigation.width(), 800)
    navigation.show()
    qtbot.waitExposed(navigation)
    navigation.set_current_route("17")
    navigation.resize(navigation.width(), 300)
    qtbot.waitUntil(lambda: navigation.is_route_visible("17"))
    assert navigation.current_route() == "17"


@pytest.mark.serial
def test_routes_near_a_category_start_bring_their_header_into_view(qtbot):
    navigation = _tall_navigation(qtbot, show=False, height=250)
    for title in navigation.groups():
        navigation.set_group_expanded(title, True, animated=False)
    navigation.show()
    qtbot.waitExposed(navigation)
    viewport = navigation.focus_widget().viewport()
    bar = navigation.focus_widget().verticalScrollBar()
    navigation.set_current_route("r1-0")
    qtbot.waitUntil(lambda: bar.value() == 0)

    def header_visible(title):
        return navigation.header_widget(title).mapTo(viewport, QPoint(0, 0)).y() >= 0

    def scroll_to_top_of(widget):
        bar.setValue(bar.value() + widget.mapTo(viewport, QPoint(0, 0)).y())

    # 组首子项在视口顶端、分类标题刚好在上沿外：改选它时一并露出标题。
    scroll_to_top_of(navigation.items["r2-0"])
    assert navigation.is_route_visible("r2-0") and not header_visible("分类2")
    navigation.set_current_route("r2-0")
    qtbot.waitUntil(lambda: header_visible("分类2") and navigation.is_route_visible("r2-0"))

    # 方向键同样露出分类标题。
    navigation.set_current_route("r2-1")
    qtbot.waitUntil(lambda: navigation.is_route_visible("r2-1"))
    scroll_to_top_of(navigation.items["r2-1"])
    assert not header_visible("分类2")
    qtbot.keyClick(navigation.focus_widget(), Qt.Key_Up)
    assert navigation.current_route() == "r2-0"
    qtbot.waitUntil(lambda: header_visible("分类2") and navigation.is_route_visible("r2-0"))

    # 组内靠后的子项不为了标题挪动视口。
    scroll_to_top_of(navigation.items["r2-0"])
    qtbot.wait(300)
    position = bar.value()
    assert navigation.is_route_visible("r2-4") and not header_visible("分类2")
    navigation.set_current_route("r2-4")
    qtbot.wait(300)
    assert bar.value() == position


@pytest.mark.serial
def test_focus_ring_follows_the_keyboard_and_is_painted(qtbot, monkeypatch):
    from gui import design_tokens

    monkeypatch.setattr(design_tokens, "isDarkTheme", lambda: False)
    navigation = _tall_navigation(qtbot, show=True, height=420)
    navigation.setProperty("reduceDisclosureMotion", True)
    navigation.set_current_route("r1-0")
    view = navigation.focus_widget()
    view.setFocus()
    qtbot.waitUntil(view.hasFocus)
    assert navigation.shows_focus_ring(navigation.items["r1-0"])
    qtbot.keyClick(view, Qt.Key_Home)
    header = navigation.header_widget("分类1")
    assert navigation.shows_focus_ring(header) and not navigation.shows_focus_ring(navigation.items["r1-0"])
    accent = design_tokens.swiss_colors().accent.lower()
    image = header.grab().toImage()
    rect = header.inset_rect()
    # 1 px 强调色焦点环沿行边缘绘制。
    assert image.pixelColor(int(rect.center().x()), int(rect.top())).name() == accent
    view.clearFocus()
    assert not navigation.shows_focus_ring(header)


def test_content_title_leads_and_repeated_first_headings_are_hidden(qtbot):
    from qfluentwidgets import SettingCard, SettingCardGroup
    from PyQt5.QtWidgets import QWidget

    from gui.main_window import MainWindow
    from gui.pages.settings_page import SPEECH_SUBPAGE_ROUTES, TAB_SPECS, _first_heading

    window = MainWindow()
    qtbot.addWidget(window)
    page = window.settings_page
    page.content_title.ensurePolished()
    title_font = page.content_title.font()
    group_font = page.findChild(QWidget, "translate").findChildren(SettingCardGroup)[0].titleLabel.font()
    assert title_font.pixelSize() >= group_font.pixelSize()
    assert title_font.weight() > group_font.weight()

    # 内容头已显示子项名：这几项紧跟的同名标题只隐藏，分组对象、名称与卡片都在。
    for key in ("output", "bili-recommend", "appearance-material"):
        title = next(title for route, title, _ in TAB_SPECS if route == key)
        group = next(
            group for group in page.findChild(QWidget, key).findChildren(SettingCardGroup)
            if group.titleLabel.text() == title
        )
        assert group.titleLabel.isHidden(), key
        assert not group.isHidden() and group.findChildren(SettingCard)
    account_layout = window.bili_upload_page.account_card.layout()
    account_heading = account_layout.itemAt(0).widget()
    assert account_heading.text() == "B站账号" and account_heading.isHidden()
    assert not page.findChild(QWidget, "translate").findChildren(SettingCardGroup)[0].titleLabel.isHidden()

    # 语音子页的同义分组标题也只隐藏标签；可收起分组的「收起」按钮仍在。
    from gui.pages.settings_page import SPEECH_REPEATED_HEADINGS

    for key, heading in SPEECH_REPEATED_HEADINGS.items():
        groups = [
            group for group in page.findChild(QWidget, key).findChildren(SettingCardGroup)
            if group.titleLabel.text() == heading
        ]
        assert len(groups) == 1, key
        group = groups[0]
        assert group.titleLabel.isHidden(), key
        assert not group.isHidden(), key
        toggle = getattr(group, "toggleButton", None)
        assert toggle is None or not toggle.isHidden(), key
    assert window.whisper_transcribe_page._whisper_basic_settings_group.titleLabel.isHidden()

    # 隐藏之后，其余子项（语音子页另见上方）顶部不再与内容头重名。
    for key, title, _ in TAB_SPECS:
        if key in SPEECH_SUBPAGE_ROUTES:
            continue
        heading = _first_heading(page.findChild(QWidget, key))
        if heading is not None and not heading[0].isHidden():
            assert heading[0].text().replace(" ", "") != title.replace(" ", ""), key


def _settings_window(qtbot, size=(1100, 800), *, reduce_motion=True):
    from PyQt5.QtWidgets import QApplication

    from gui.main_window import MainWindow
    from tests.test_window_backdrop_ui import _show

    window = MainWindow()
    _show(qtbot, window)
    window.reduce_motion_switch.setChecked(reduce_motion)
    window.resize(*size)
    qtbot.waitExposed(window)
    page = window.settings_page
    window.switchTo(page)
    window.stackedWidget.finishTransition()
    QApplication.processEvents()
    return window, page


def _show_settings_route(qtbot, page, key):
    from PyQt5.QtWidgets import QWidget

    page.show_route(key)
    target = page.findChild(QWidget, key)
    qtbot.waitUntil(lambda: page.stack.currentWidget() is target and target.isVisible())
    return target


@pytest.mark.serial
def test_keyboard_enters_content_switches_routes_and_resets_scroll(qtbot, backdrop_ui):  # noqa: F811
    from PyQt5.QtWidgets import QApplication

    window, page = _settings_window(qtbot)
    window.activateWindow()
    listing = page.navigation.focus_widget()
    translate = _show_settings_route(qtbot, page, "translate")
    listing.setFocus()
    qtbot.waitUntil(listing.hasFocus)

    # Tab 从导航直接进入右侧最上方的控件。
    qtbot.keyClick(listing, Qt.Key_Tab)
    qtbot.waitUntil(lambda: QApplication.focusWidget() is window.source_lang_combo)

    # 内容里按 Ctrl+PgDown 换到下一项，焦点落回导航；Ctrl+PgUp 回来时从顶部看起。
    translate.verticalScrollBar().setValue(translate.verticalScrollBar().maximum())
    assert translate.verticalScrollBar().value() > 0
    qtbot.keyClick(window.source_lang_combo, Qt.Key_PageDown, Qt.ControlModifier)
    assert page.navigation.current_route() == "terms"
    assert page.content_title.text() == "术语与专名"
    qtbot.waitUntil(listing.hasFocus)
    qtbot.keyClick(listing, Qt.Key_PageUp, Qt.ControlModifier)
    assert page.navigation.current_route() == "translate"
    assert page.stack.currentWidget() is translate
    assert translate.verticalScrollBar().value() == 0

    # 两端不回绕。
    _show_settings_route(qtbot, page, "api")
    qtbot.keyClick(listing, Qt.Key_PageUp, Qt.ControlModifier)
    assert page.navigation.current_route() == "api"
    _show_settings_route(qtbot, page, "appearance-material")
    qtbot.keyClick(listing, Qt.Key_PageDown, Qt.ControlModifier)
    assert page.navigation.current_route() == "appearance-material"

    # 往返换子项不改变子项内部的展开状态。
    _show_settings_route(qtbot, page, "speech-whisper")
    section = window.whisper_transcribe_page._whisper_basic_settings_group
    section.toggleButton.setChecked(False)
    qtbot.keyClick(listing, Qt.Key_PageDown, Qt.ControlModifier)
    assert page.navigation.current_route() == "speech-quality"
    qtbot.keyClick(listing, Qt.Key_PageUp, Qt.ControlModifier)
    assert page.navigation.current_route() == "speech-whisper"
    assert not section.toggleButton.isChecked()
    assert section.body.isHidden()
    window.close()


@pytest.mark.serial
@pytest.mark.parametrize("route", ["speech-advanced", "appearance-material"])
def test_dense_routes_fit_an_800_wide_window_without_horizontal_scroll(
    qtbot, backdrop_ui, route  # noqa: F811
):
    from PyQt5.QtCore import QPoint
    from PyQt5.QtWidgets import QApplication, QScrollArea, QWidget

    from gui.pages.settings_page import _outer_scroll_areas

    window, page = _settings_window(qtbot, (800, 620))
    current = _show_settings_route(qtbot, page, route)
    for _ in range(5):
        QApplication.processEvents()
    outer = _outer_scroll_areas(current)
    assert outer, route
    for area in [*outer, *current.findChildren(QScrollArea)]:
        if area.isVisible():
            assert area.horizontalScrollBar().maximum() == 0, (route, area.objectName())
    for area in outer:
        viewport = area.viewport()
        for widget in area.widget().findChildren(QWidget):
            if not widget.isVisible() or not widget.focusPolicy() & Qt.TabFocus:
                continue
            left = widget.mapTo(viewport, QPoint(0, 0)).x()
            assert 0 <= left and left + widget.width() <= viewport.width(), (
                route, widget.objectName() or type(widget).__name__, left, widget.width(),
                viewport.width(),
            )
    window.close()


@pytest.mark.serial
def test_content_transition_follows_route_order_and_ends_on_the_target_page(qtbot, backdrop_ui):  # noqa: F811
    from PyQt5.QtWidgets import QWidget

    window, page = _settings_window(qtbot, reduce_motion=False)
    view = page.stack.view
    navigation = page.navigation
    navigation.focus_widget().setFocus()
    qtbot.waitUntil(navigation.focus_widget().hasFocus)
    assert page.stack.count() == 19

    terms = page.findChild(QWidget, "terms")
    page.show_route("terms")
    # currentWidget 立即换成目标页；动画只是视觉：快照层盖在上面，方向随路由顺序。
    assert page.stack.currentWidget() is terms
    assert view._layer.isVisible() and view._layer.direction == 1
    assert navigation.focus_widget().hasFocus()
    qtbot.waitUntil(lambda: not view._layer.isVisible())
    assert terms.isVisible() and page.content_title.text() == "术语与专名"
    assert navigation.focus_widget().hasFocus()

    page.show_route("api")
    assert view._layer.isVisible() and view._layer.direction == -1
    qtbot.waitUntil(lambda: not view._layer.isVisible())
    assert page.stack.currentWidget() is page.findChild(QWidget, "api")

    # 过渡中按 Tab：先落定，再进入新页面最上方的控件，而不是落在隐藏页面上。
    page.show_route("translate")
    assert view._layer.isVisible()
    qtbot.keyClick(navigation.focus_widget(), Qt.Key_Tab)
    assert not view._layer.isVisible()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is window.source_lang_combo)

    # 主题或背景刷新前落定过渡，快照不会带着旧主题留在屏幕上。
    page.show_route("output")
    assert view._layer.isVisible()
    window._finish_settings_transition()
    assert not view._layer.isVisible()
    assert page.findChild(QWidget, "output").isVisible()
    window.close()


@pytest.mark.serial
def test_reduced_motion_switches_content_and_navigation_instantly(qtbot, backdrop_ui):  # noqa: F811
    from PyQt5.QtWidgets import QWidget

    from gui.animated_visibility import HeightTransition

    window, page = _settings_window(qtbot, reduce_motion=True)
    navigation = page.navigation
    page.show_route("speech-whisper")
    target = page.findChild(QWidget, "speech-whisper")
    assert page.stack.currentWidget() is target and target.isVisible()
    assert not page.stack.view._layer.isVisible()
    assert navigation.is_group_expanded("语音转字幕")
    assert not navigation.indicator_animating()
    assert not any(
        transition.animation.state() != QAbstractAnimation.Stopped
        for transition in page.findChildren(HeightTransition)
    )
    window.close()


@pytest.mark.serial
def test_cross_page_entry_points_reveal_the_collapsed_category(qtbot, backdrop_ui):  # noqa: F811
    window, page = _settings_window(qtbot)
    navigation = page.navigation
    assert navigation.groups() == ["翻译", "语音转字幕", "在线视频与投稿", "应用"]
    assert navigation.is_group_expanded("翻译")
    assert not navigation.is_group_expanded("在线视频与投稿")
    assert not navigation.is_group_expanded("应用")

    window._open_bili_template_settings()
    assert navigation.current_route() == "bili-templates"
    assert navigation.is_group_expanded("在线视频与投稿")
    qtbot.waitUntil(lambda: navigation.is_route_visible("bili-templates"))
    window._open_speech_components_page()
    assert navigation.current_route() == "components"
    assert navigation.is_group_expanded("应用")
    qtbot.waitUntil(lambda: navigation.is_route_visible("components"))
    assert page.stack.currentWidget().isAncestorOf(page.components_page)
    window.close()


@pytest.mark.serial
@pytest.mark.parametrize("entry", ["components", "bili-templates"])
def test_cross_page_entry_from_another_page_reveals_the_route_once_shown(
    qtbot, backdrop_ui, entry  # noqa: F811
):
    """从别的页面跳入：路由在设置页仍隐藏（主页面过渡中）时选中，显示后仍要滚入视口。"""
    from PyQt5.QtWidgets import QApplication

    window, page = _settings_window(qtbot, (800, 620), reduce_motion=False)
    navigation = page.navigation
    navigation.set_group_expanded("语音转字幕", True, animated=False)
    for _ in range(3):
        QApplication.processEvents()
    window.switchTo(window.bili_upload_page)
    window.stackedWidget.finishTransition()
    QApplication.processEvents()
    assert not page.isVisible()

    if entry == "components":
        window._open_speech_components_page()
    else:
        window._open_bili_template_settings()
    assert navigation.current_route() == entry
    qtbot.waitUntil(lambda: page.isVisible() and not window.stackedWidget.view._layer.isVisible())
    bar = navigation.focus_widget().verticalScrollBar()
    assert bar.maximum() > 0  # 内容高于视口，确实需要滚动
    qtbot.waitUntil(lambda: navigation.is_route_visible(entry))

    # 落定后，手动滚开不会因之后的分类收起而被拉回。
    bar.setValue(0)
    navigation.set_group_expanded("翻译", False, animated=False)
    for _ in range(5):
        QApplication.processEvents()
    qtbot.wait(50)
    assert bar.value() == 0
    window.close()
