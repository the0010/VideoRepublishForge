"""Two-level collapsible settings navigation.

Level 1 is a category header (chevron, larger and heavier text); level 2 is a
route row indented under it.  The rows are real buttons so each keeps its name
for assistive technology; the selected fill and 3 px accent bar are *not* part
of any row.  One indicator is painted behind the rows and slides between them,
so it stays attached to its row while categories above expand or collapse.

Motion (all skipped when the page is not on screen or "reduce motion" is on):

* category expand/collapse: :class:`gui.animated_visibility.HeightTransition`
  (200 ms, InOutCubic) with the chevron rotation derived from the body height;
* selection indicator: 200 ms OutCubic, retargeted from the frame on screen;
* scroll-into-view: same 200 ms OutCubic, settled to an exact value afterwards.

Keyboard focus lives on one widget (:meth:`SettingsNavigation.focus_widget`);
the focus ring follows a "focus row" that may be a header, so collapsing a
category that holds the focus simply moves the ring to its header.
"""

from __future__ import annotations

from PyQt5.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QRegion
from PyQt5.QtWidgets import (
    QAbstractButton,
    QFrame,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from gui.animated_visibility import motion_reduced, set_animated_visible
from gui.components.workspace_shell import paint_pane_row_background
from gui.design_tokens import (
    SETTINGS_NAV_GROUP_SPACING,
    SETTINGS_NAV_HEADER_FONT_SIZE,
    SETTINGS_NAV_HEADER_HEIGHT,
    SETTINGS_NAV_ROW_FONT_SIZE,
    SETTINGS_NAV_ROW_HEIGHT,
    SETTINGS_NAV_ROW_INDENT,
    SETTINGS_NAV_SLIDE_MS,
    SETTINGS_NAV_TEXT_INSET,
    SETTINGS_NAV_WIDTH,
    WORKSPACE_SURFACE_RADIUS,
    swiss_colors,
)
from gui.font_weight import font_bold_enabled
from gui.theme_surfaces import surface_color


#: Rows are drawn inside their cell by this much (same inset the list used).
_ROW_INSET_X = 2
_ROW_INSET_Y = 1
#: Breathing room above the first and below the last group.
_CONTENT_PAD = 2
#: A route this close to its category start also brings the header into view.
_HEADING_REVEAL_ROUTES = 3
_CHEVRON_RIGHT = 20
_RIGHT_PAD = 8


class _Row(QAbstractButton):
    """A category header (``key`` empty) or one route of a category."""

    def __init__(self, nav: "SettingsNavigation", group: "_Group", text: str, key: str, parent) -> None:
        super().__init__(parent)
        self._nav = nav
        self.group = group
        self.key = key
        self.is_header = not key
        self.setText(text)
        self.setToolTip(text)
        self.setAccessibleName(text)
        self.setFocusPolicy(Qt.NoFocus)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setFixedHeight(SETTINGS_NAV_HEADER_HEIGHT if self.is_header else SETTINGS_NAV_ROW_HEIGHT)
        self.clicked.connect(lambda: nav._row_clicked(self))

    def sizeHint(self):
        return QSize(120, self.height())

    def minimumSizeHint(self):
        return QSize(0, self.height())

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def inset_rect(self) -> QRectF:
        return QRectF(self.rect()).adjusted(_ROW_INSET_X, _ROW_INSET_Y, -_ROW_INSET_X, -_ROW_INSET_Y)

    def text_font(self, selected: bool) -> QFont:
        font = QFont(self.font())
        bold = font_bold_enabled()
        if self.is_header:
            font.setPixelSize(SETTINGS_NAV_HEADER_FONT_SIZE)
            font.setWeight(QFont.Bold if bold else QFont.DemiBold)
        else:
            font.setPixelSize(SETTINGS_NAV_ROW_FONT_SIZE)
            if selected:
                font.setWeight(QFont.Bold if bold else QFont.DemiBold)
            else:
                font.setWeight(QFont.DemiBold if bold else QFont.Normal)
        return font

    def paintEvent(self, event) -> None:
        nav = self._nav
        colors = swiss_colors()
        enabled = self.isEnabled()
        hovered = enabled and self.underMouse() and nav.indicator_row is not self
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        paint_pane_row_background(
            painter,
            self.inset_rect(),
            active=False,
            hovered=hovered,
            focused=nav.shows_focus_ring(self),
        )
        font = self.text_font(nav.current_row is self)
        painter.setFont(font)
        painter.setPen(QColor(colors.text if enabled else colors.muted))
        left = SETTINGS_NAV_TEXT_INSET + (0 if self.is_header else SETTINGS_NAV_ROW_INDENT)
        right = self.width() - _RIGHT_PAD - (_CHEVRON_RIGHT if self.is_header else 0)
        text_rect = QRect(left, 0, max(0, right - left), self.height())
        text = QFontMetrics(font).elidedText(self.text(), Qt.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, text)
        if self.is_header:
            self._paint_chevron(painter, colors, enabled, hovered)
        painter.end()

    def _paint_chevron(self, painter: QPainter, colors, enabled: bool, hovered: bool) -> None:
        painter.save()
        painter.translate(self.width() - _CHEVRON_RIGHT + 4, self.height() / 2)
        painter.rotate(90 * self.group.expansion())
        color = QColor(colors.text if hovered else colors.muted)
        if not enabled:
            color.setAlphaF(0.6)
        painter.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawPolyline(QPointF(-2, -4), QPointF(2, 0), QPointF(-2, 4))
        painter.restore()


class _Body(QWidget):
    """Route rows at fixed positions; clipped, never squeezed, while collapsing.

    A layout would compress the rows into the shrinking height and overlap
    their text mid-animation, so rows keep their own cells instead.
    """

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.rows: list[_Row] = []
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def add_row(self, row: _Row) -> None:
        self.rows.append(row)
        self._place()
        row.show()
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        return QSize(120, len(self.rows) * SETTINGS_NAV_ROW_HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, len(self.rows) * SETTINGS_NAV_ROW_HEIGHT)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place()

    def _place(self) -> None:
        for index, row in enumerate(self.rows):
            row.setGeometry(0, index * SETTINGS_NAV_ROW_HEIGHT, self.width(), SETTINGS_NAV_ROW_HEIGHT)


class _Group(QWidget):
    """Header row plus a body that holds the routes and collapses by height."""

    def __init__(self, nav: "SettingsNavigation", title: str, expanded: bool) -> None:
        super().__init__(nav._content)
        self.nav = nav
        self.title = title
        self.expanded = expanded
        self.routes: list[_Row] = []
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.header = _Row(nav, self, title, "", self)
        self.body = _Body(self)
        layout.addWidget(self.header)
        layout.addWidget(self.body)
        if not expanded:
            self.body.hide()
        self.sync_description()

    def add_route(self, key: str, text: str) -> _Row:
        row = _Row(self.nav, self, text, key, self.body)
        self.routes.append(row)
        self.body.add_row(row)
        return row

    def sync_description(self) -> None:
        self.header.setAccessibleDescription("已展开" if self.expanded else "已折叠")

    def final_height(self) -> int:
        """Height once any running expand/collapse has finished."""
        body = len(self.routes) * SETTINGS_NAV_ROW_HEIGHT if self.expanded else 0
        return SETTINGS_NAV_HEADER_HEIGHT + body

    def expansion(self) -> float:
        """0 (collapsed) .. 1 (expanded) as currently on screen."""
        transition = getattr(self.body, "_height_transition", None)
        if transition is not None and transition.animation.state() != QAbstractAnimation.Stopped:
            full = len(self.routes) * SETTINGS_NAV_ROW_HEIGHT
            return min(1.0, max(0.0, self.body.height() / full)) if full else 0.0
        return 1.0 if self.expanded else 0.0

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.header.update()
        self.nav._content.update()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self.nav._content.update()


class _Content(QWidget):
    """The scrolled column; paints the sliding indicator behind the rows."""

    def __init__(self, nav: "SettingsNavigation") -> None:
        super().__init__()
        self._nav = nav

    def paintEvent(self, event) -> None:
        self._nav._paint_indicator(self)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # The scroll range follows this height; a reveal clamped by the old
        # range (expansion still in flight, or done while hidden) retries now.
        if self._nav._reveal_rows is not None:
            self._nav._settle_timer.start(0)


class _NavigationView(QScrollArea):
    """Focus holder and scroller; forwards keys to the navigation."""

    def __init__(self, nav: "SettingsNavigation") -> None:
        super().__init__(nav)
        self._nav = nav

    def keyPressEvent(self, event) -> None:
        if not self._nav._handle_key(event):
            super().keyPressEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self._nav._content.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self._nav._content.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._nav._view_resized()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # A route chosen while the page was hidden (e.g. from another page during
        # the page transition) scrolled against a stale range; settle it now.
        self._nav._view_resized()


def _lerp_rect(first: QRectF, second: QRectF, amount: float) -> QRectF:
    return QRectF(
        first.x() + (second.x() - first.x()) * amount,
        first.y() + (second.y() - first.y()) * amount,
        first.width() + (second.width() - first.width()) * amount,
        first.height() + (second.height() - first.height()) * amount,
    )


class SettingsNavigation(QWidget):
    """设置页左侧的两级分类导航：可折叠的分类标题 + 子项。"""

    routeChanged = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("settingsNavigation")
        self.setFixedWidth(SETTINGS_NAV_WIDTH)
        self.setProperty("swissSurface", True)
        self._groups: list[_Group] = []
        self._by_title: dict[str, _Group] = {}
        self._items: dict[str, _Row] = {}
        self._current: _Row | None = None
        self._focus_row: _Row | None = None
        self._indicator_row: _Row | None = None
        self._indicator_from: QRectF | None = None
        self._indicator_from_group: _Group | None = None
        self._reveal_rows: tuple[_Row, _Row] | None = None
        self._scroll_goal: int | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        self._view = _NavigationView(self)
        self._view.setObjectName("settingsNavigationView")
        self._view.setFrameShape(QFrame.NoFrame)
        self._view.setWidgetResizable(True)
        self._view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._view.setFocusPolicy(Qt.StrongFocus)
        self._view.setAccessibleName("设置分类")
        self._view.viewport().setAutoFillBackground(False)
        self._content = _Content(self)
        self._view.setWidget(self._content)
        # QScrollArea.setWidget() turns the background fill on; this column sits
        # on the sidebar surface that SettingsNavigation paints itself.
        self._content.setAutoFillBackground(False)
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, _CONTENT_PAD, 0, _CONTENT_PAD)
        self._content_layout.setSpacing(SETTINGS_NAV_GROUP_SPACING)
        self._content_layout.addStretch(1)
        layout.addWidget(self._view)
        self.setFocusProxy(self._view)

        self._indicator_anim = QVariantAnimation(self)
        self._indicator_anim.setStartValue(0.0)
        self._indicator_anim.setEndValue(1.0)
        self._indicator_anim.setDuration(SETTINGS_NAV_SLIDE_MS)
        self._indicator_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._indicator_anim.valueChanged.connect(lambda _value: self._content.update())
        self._indicator_anim.finished.connect(self._indicator_finished)

        self._scroll_anim = QVariantAnimation(self)
        self._scroll_anim.setDuration(SETTINGS_NAV_SLIDE_MS)
        self._scroll_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._scroll_anim.valueChanged.connect(self._scroll_tick)
        self._scroll_anim.finished.connect(self._scroll_finished)

        # Layout and scroll range settle one event-loop pass after a change.
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._settle_scroll)

    # ------------------------------------------------------------- building

    def add_group(self, title: str, *, expanded: bool = True) -> None:
        if title in self._by_title:
            raise ValueError(f"duplicate group: {title}")
        group = _Group(self, title, bool(expanded))
        self._groups.append(group)
        self._by_title[title] = group
        self._content_layout.insertWidget(self._content_layout.count() - 1, group)

    def add_route(self, key: str, text: str) -> None:
        if key in self._items:
            raise ValueError(f"duplicate route: {key}")
        if not self._groups:
            raise RuntimeError("add_group() must precede add_route()")
        self._items[key] = self._groups[-1].add_route(key, text)

    # --------------------------------------------------------------- public

    @property
    def items(self) -> dict[str, _Row]:
        return self._items.copy()

    def groups(self) -> list[str]:
        return [group.title for group in self._groups]

    def header_widget(self, title: str) -> QAbstractButton:
        """The category header button (click toggles it)."""
        return self._by_title[title].header

    def focus_widget(self) -> QWidget:
        """The widget that holds keyboard focus for the whole navigation."""
        return self._view

    def focus_target(self) -> str:
        """Route key (or category title) that carries the focus ring."""
        row = self._effective_focus_row()
        if row is None:
            return ""
        return row.text() if row.is_header else row.key

    def current_route(self) -> str:
        return self._current.key if self._current is not None else ""

    def set_current_route(self, key: str) -> None:
        row = self._items.get(key)
        if row is None:
            return
        animate = self._can_animate()
        changed = row is not self._current
        if changed and self._current is not None:
            self._current.setAccessibleDescription("")
        self._current = row
        row.setAccessibleDescription("当前项")
        self._focus_row = row
        if not row.group.expanded:
            self._set_expanded(row.group, True, animated=animate, reveal=False)
        self._sync_indicator(animate)
        self._reveal(self._route_reveal_rows(row), animated=animate)
        self._content.update()
        if changed:
            self.routeChanged.emit(key)

    def move_route(self, step: int) -> bool:
        """切到相邻的第 ``step`` 个子项；已在两端时不动并返回 False。

        目标子项所在分类折叠时会随之展开。
        """
        keys = list(self._items)
        current = self.current_route()
        if current not in keys:
            return False
        index = keys.index(current) + step
        if not 0 <= index < len(keys) or index == keys.index(current):
            return False
        self.set_current_route(keys[index])
        return True

    def set_group_expanded(self, title: str, expanded: bool, *, animated: bool = True) -> None:
        group = self._by_title.get(title)
        if group is not None:
            self._set_expanded(group, bool(expanded), animated=animated, reveal=True)

    def is_group_expanded(self, title: str) -> bool:
        group = self._by_title.get(title)
        return group.expanded if group is not None else False

    # ------------------------------------------------- geometry for callers

    def visual_rect(self, key: str) -> QRectF:
        """Inset rectangle of a route in the scrolled column's coordinates."""
        row = self._items[key]
        return self._live_rect(row)

    def header_rect(self, title: str) -> QRectF:
        return self._live_rect(self._by_title[title].header)

    def indicator_rect(self) -> QRectF | None:
        """Where the selection indicator is drawn right now (column coordinates)."""
        return self._indicator_rect()

    def indicator_animating(self) -> bool:
        return self._indicator_anim.state() != QAbstractAnimation.Stopped

    def is_route_visible(self, key: str) -> bool:
        """The route's whole row lies inside the scroll viewport."""
        row = self._items.get(key)
        if row is None or not row.isVisibleTo(self._content):
            return False
        top_left = row.mapTo(self._view.viewport(), QPoint(0, 0))
        return self._view.viewport().rect().contains(QRect(top_left, row.size()))

    # ----------------------------------------------------------- animation

    def _can_animate(self) -> bool:
        return self.isVisible() and not motion_reduced(self)

    def _live_rect(self, row: _Row) -> QRectF:
        origin = row.mapTo(self._content, QPoint(0, 0))
        return QRectF(origin.x(), origin.y(), row.width(), row.height()).adjusted(
            _ROW_INSET_X, _ROW_INSET_Y, -_ROW_INSET_X, -_ROW_INSET_Y
        )

    @property
    def current_row(self) -> _Row | None:
        return self._current

    @property
    def indicator_row(self) -> _Row | None:
        return self._indicator_row

    def _desired_indicator_row(self) -> _Row | None:
        row = self._current
        if row is None:
            return None
        # A collapsed category shows the selection on its header.
        return row if row.group.expanded else row.group.header

    def _indicator_rect(self) -> QRectF | None:
        row = self._indicator_row
        if row is None or not row.isVisibleTo(self._content):
            return None
        target = self._live_rect(row)
        if self._indicator_from is not None and self._indicator_anim.state() != QAbstractAnimation.Stopped:
            return _lerp_rect(self._indicator_from, target, float(self._indicator_anim.currentValue()))
        return target

    def _sync_indicator(self, animated: bool) -> None:
        desired = self._desired_indicator_row()
        if desired is self._indicator_row:
            return
        # Capture the frame on screen before the target changes, so a retarget
        # in mid-slide continues from where the indicator visibly is.
        previous = self._indicator_rect() if self._indicator_row is not None else None
        if previous is not None:
            self._indicator_from_group = self._indicator_row.group
        self._indicator_row = desired
        self._indicator_anim.stop()
        if animated and previous is not None and desired is not None:
            self._indicator_from = previous
            self._indicator_anim.start()
        else:
            self._indicator_from = None
        self._content.update()

    def _indicator_finished(self) -> None:
        self._indicator_from = None
        self._content.update()

    def _paint_indicator(self, content: QWidget) -> None:
        rect = self._indicator_rect()
        if rect is None:
            return
        painter = QPainter(content)
        # The indicator may glide across the categories between its old and new
        # row, but only over what is visible of them: a body that is still
        # expanding or collapsing is clipped by its height, and its rows must
        # not leak a fill onto the category below.
        target = self._indicator_row.group
        origin = (
            self._indicator_from_group
            if self._indicator_from is not None and self._indicator_from_group in self._groups
            else target
        )
        low, high = sorted((self._groups.index(origin), self._groups.index(target)))
        region = QRegion()
        for group in self._groups[low:high + 1]:
            region = region.united(
                QRegion(group.geometry().adjusted(0, 0, 0, SETTINGS_NAV_GROUP_SPACING))
            )
        painter.setClipRegion(region)
        paint_pane_row_background(painter, rect, active=True, hovered=False, focused=False)
        painter.end()

    # -------------------------------------------------------------- expand

    def _set_expanded(self, group: _Group, expanded: bool, *, animated: bool, reveal: bool) -> None:
        if group.expanded == expanded:
            return
        group.expanded = expanded
        group.sync_description()
        animate = animated and self._can_animate()
        set_animated_visible(group.body, expanded, animated=animate)
        # Focus that sat on a route of a collapsing category moves to its header.
        if not expanded and self._focus_row is not None and self._focus_row.group is group:
            self._focus_row = group.header
        self._sync_indicator(animate)
        if reveal and expanded and group.routes:
            self._reveal((group.header, group.routes[-1]), animated=animate)
        self._content.update()

    # --------------------------------------------------------------- scroll

    def _route_reveal_rows(self, row: _Row) -> tuple[_Row, _Row]:
        if row.is_header:
            return row, row
        # Near the start of a category the header comes along when it fits.
        if row.group.routes.index(row) < _HEADING_REVEAL_ROUTES:
            return row.group.header, row
        return row, row

    def _final_extent(self, row: _Row) -> tuple[int, int]:
        """(top, bottom) of ``row`` in the column once all expand/collapse is done."""
        y = _CONTENT_PAD
        for group in self._groups:
            if group is row.group:
                if row.is_header:
                    return y, y + SETTINGS_NAV_HEADER_HEIGHT
                top = y + SETTINGS_NAV_HEADER_HEIGHT + group.routes.index(row) * SETTINGS_NAV_ROW_HEIGHT
                return top, top + SETTINGS_NAV_ROW_HEIGHT
            y += group.final_height() + SETTINGS_NAV_GROUP_SPACING
        return y, y

    def _final_content_height(self) -> int:
        heights = [group.final_height() for group in self._groups]
        spacing = SETTINGS_NAV_GROUP_SPACING * max(0, len(heights) - 1)
        return _CONTENT_PAD * 2 + sum(heights) + spacing

    def _scroll_target(self, rows: tuple[_Row, _Row]) -> int | None:
        bar = self._view.verticalScrollBar()
        viewport = self._view.viewport().height()
        top = self._final_extent(rows[0])[0]
        bottom = self._final_extent(rows[1])[1]
        position = self._scroll_goal if self._scroll_goal is not None else bar.value()
        if bottom - top > viewport:
            # Too tall to show whole: the part that matters (the row) wins.
            top = self._final_extent(rows[1])[0]
        content = self._final_content_height()
        if top < position:
            wanted = 0 if top <= _CONTENT_PAD else top
        elif bottom > position + viewport:
            wanted = content - viewport if bottom >= content - _CONTENT_PAD else bottom - viewport
        else:
            return None
        return max(0, min(wanted, max(0, content - viewport)))

    def _reveal(self, rows: tuple[_Row, _Row], *, animated: bool) -> None:
        self._reveal_rows = rows
        target = self._scroll_target(rows)
        if target is not None:
            self._start_scroll(target, animated and self._can_animate())
        self._settle_timer.start(0)

    def _start_scroll(self, target: int, animated: bool) -> None:
        bar = self._view.verticalScrollBar()
        self._scroll_anim.stop()
        self._scroll_goal = None
        if not animated:
            bar.setValue(target)
            return
        if bar.value() == target:
            return
        self._scroll_goal = target
        self._scroll_anim.setStartValue(bar.value())
        self._scroll_anim.setEndValue(target)
        self._scroll_anim.start()

    def _scroll_tick(self, value) -> None:
        self._view.verticalScrollBar().setValue(int(round(value)))

    def _scroll_finished(self) -> None:
        self._scroll_goal = None
        self._settle_scroll()

    def _settle_scroll(self) -> None:
        """Re-apply the last reveal once layout and scroll range are current."""
        if self._reveal_rows is None or self._scroll_anim.state() != QAbstractAnimation.Stopped:
            return
        target = self._scroll_target(self._reveal_rows)
        if target is not None:
            bar = self._view.verticalScrollBar()
            bar.setValue(target)
            if bar.value() != target:
                # Range not caught up yet; _Content.resizeEvent retries.
                return
        # Done: later layout changes must not pull a manual scroll back.
        self._reveal_rows = None

    def _view_resized(self) -> None:
        # The viewport's new height settles after the parent layout resizes.
        if self._current is not None:
            self._reveal_rows = self._route_reveal_rows(self._current)
            self._settle_timer.start(0)

    # ------------------------------------------------------------ keyboard

    def _effective_focus_row(self) -> _Row | None:
        row = self._focus_row or self._current
        if row is None and self._groups:
            row = self._groups[0].header
        if row is not None and not row.is_header and not row.group.expanded:
            row = row.group.header
        return row

    def shows_focus_ring(self, row: _Row) -> bool:
        return self._view.hasFocus() and row is self._effective_focus_row()

    def _navigable_rows(self) -> list[_Row]:
        rows: list[_Row] = []
        for group in self._groups:
            rows.append(group.header)
            if group.expanded:
                rows.extend(route for route in group.routes if route.isEnabled())
        return rows

    def _focus_move(self, row: _Row) -> None:
        """Move the focus ring; a route also becomes the selected one."""
        if row.is_header:
            self._focus_row = row
            self._reveal((row, row), animated=self._can_animate())
            self._content.update()
        else:
            self.set_current_route(row.key)

    def _toggle(self, group: _Group) -> None:
        self._set_expanded(group, not group.expanded, animated=True, reveal=True)

    def _row_clicked(self, row: _Row) -> None:
        self._view.setFocus(Qt.MouseFocusReason)
        if row.is_header:
            self._focus_row = row
            self._toggle(row.group)
        else:
            self.set_current_route(row.key)
        self._content.update()

    def _handle_key(self, event) -> bool:
        modifiers = event.modifiers() & ~Qt.KeypadModifier
        if modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            return False
        key = event.key()
        rows = self._navigable_rows()
        row = self._effective_focus_row()
        if not rows or row is None:
            return False
        if row not in rows:
            row = row.group.header
        index = rows.index(row)
        if key in (Qt.Key_Down, Qt.Key_Up):
            step = 1 if key == Qt.Key_Down else -1
            self._focus_move(rows[max(0, min(len(rows) - 1, index + step))])
        elif key == Qt.Key_Home:
            self._focus_move(rows[0])
        elif key == Qt.Key_End:
            self._focus_move(rows[-1])
        elif key == Qt.Key_Left:
            if row.is_header:
                if row.group.expanded:
                    self._set_expanded(row.group, False, animated=True, reveal=False)
            else:
                self._focus_move(row.group.header)
        elif key == Qt.Key_Right:
            if row.is_header:
                if not row.group.expanded:
                    self._set_expanded(row.group, True, animated=True, reveal=True)
                else:
                    first = next((route for route in row.group.routes if route.isEnabled()), None)
                    if first is not None:
                        self._focus_move(first)
        elif key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            if row.is_header and not event.isAutoRepeat():
                self._toggle(row.group)
        else:
            return False
        event.accept()
        return True

    # ------------------------------------------------------------- painting

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(swiss_colors().line), 1))
        painter.setBrush(surface_color(self, role="sidebar"))
        painter.drawRoundedRect(rect, WORKSPACE_SURFACE_RADIUS, WORKSPACE_SURFACE_RADIUS)
        painter.end()
