"""SettingCard 构造辅助。

统一卡片标题、可选说明与控件布局。说明只补充单位、范围、生效时机或副作用；
可从标题与控件直接读出的信息无需重复。
"""

from __future__ import annotations

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QObject, QSize, Qt, QTimer
from PyQt5.QtWidgets import (
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIconBase, SettingCard, SettingCardGroup, TransparentPushButton

from gui.animated_visibility import set_animated_visible
from gui.design_tokens import PAGE_SECTION_SPACING

#: 卡片上下留白，撑高卡片时加在控件高度上。
_CARD_PADDING = 24


class _SettingFormRow(QWidget):
    """Let a form row shrink to one field column before it stacks."""

    def __init__(self, field: QWidget) -> None:
        super().__init__()
        self._field = field

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        width = max(
            0,
            self._field.minimumWidth(),
            self._field.minimumSizeHint().width(),
        )
        return QSize(width, hint.height())


class _SettingControlGroup(QWidget):
    """Keep a comfortable control width without imposing it on the page."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.preferred_width = 0

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(max(hint.width(), self.preferred_width), hint.height())


class FormSettingSection(SettingCardGroup):
    """Use the shared Fluent heading and card surface for a settings form."""

    def __init__(self, title: str, parent=None, *, collapsible: bool = False) -> None:
        super().__init__(title, parent)
        # Fluent's ExpandLayout keeps fixed row heights. Forms need Qt to
        # recalculate their height when fields appear, disappear or wrap.
        self.vBoxLayout.removeItem(self.cardLayout)
        self.cardLayout.deleteLater()
        self.cardLayout = QVBoxLayout()
        self.cardLayout.setContentsMargins(0, 0, 0, 0)
        # A form must use its width-dependent height. SettingCardGroup's top
        # alignment otherwise pins the nested body to its wide size hint and
        # clips wrapped text even when the section was given enough height.
        self.vBoxLayout.setAlignment(Qt.Alignment())
        self.vBoxLayout.addLayout(self.cardLayout, 1)
        self.body = QFrame(self)
        self.body.setProperty("swissCard", True)
        self.cardLayout.addWidget(self.body)
        if collapsible:
            header = QGridLayout()
            header.setContentsMargins(0, 0, 0, 0)
            self.vBoxLayout.removeWidget(self.titleLabel)
            header.addWidget(self.titleLabel, 0, 0)
            self.toggleButton = TransparentPushButton("收起", self)
            self.toggleButton.setCheckable(True)
            self.toggleButton.setChecked(True)
            self.toggleButton.setAccessibleName(f"展开或收起{title}")
            header.addWidget(self.toggleButton, 0, 1, Qt.AlignRight)
            self.vBoxLayout.insertLayout(0, header)
            self.toggleButton.toggled.connect(self._set_expanded)

    def _set_expanded(self, expanded: bool) -> None:
        focused = self.focusWidget()
        if not expanded and focused is not None and self.body.isAncestorOf(focused):
            self.toggleButton.setFocus()
        self.toggleButton.setText("收起" if expanded else "展开")
        set_animated_visible(self.body, expanded)

    def adjustSize(self) -> None:
        QWidget.adjustSize(self)


class SettingForm(QVBoxLayout):
    """Aligned settings rows that collapse completely when a field is hidden.

    Qt 5's QFormLayout keeps spacing for hidden rows. Each row here owns its
    label, field and optional explanation, so conditional settings leave no gaps.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setContentsMargins(16, 16, 16, 16)
        self.setSpacing(PAGE_SECTION_SPACING)
        self._rows: dict[QWidget, tuple[QWidget, QLabel]] = {}

    def addRow(self, label: str | QLabel, field: QWidget, hint: str = "") -> None:
        row = _SettingFormRow(field)
        grid = QGridLayout(row)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(4)
        caption = QLabel(label) if isinstance(label, str) else label
        caption.setWordWrap(True)
        caption.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        caption.setBuddy(field)
        if not field.accessibleName():
            field.setAccessibleName(caption.text().rstrip(":"))
        grid.addWidget(caption, 0, 0, Qt.AlignVCenter)
        # A bounded combo/spin box must not cap the entire grid and center its
        # label column. The expanding holder keeps all row labels aligned.
        holder = QWidget()
        controls = QHBoxLayout(holder)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(field, 1)
        controls.addStretch(0)
        grid.addWidget(holder, 0, 1)
        grid.setColumnStretch(1, 1)
        description = None
        if hint:
            description = QLabel(hint)
            description.setWordWrap(True)
            description.setProperty("muted", True)
            policy = QSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            policy.setHeightForWidth(True)
            description.setSizePolicy(policy)
            grid.addWidget(description, 1, 1)
        self._rows[field] = row, caption
        row._responsive_form_controller = _ResponsiveFormRow(
            row, grid, caption, holder, description, field
        )
        self.addWidget(row)

    def labelForField(self, field: QWidget) -> QLabel | None:
        entry = self._rows.get(field)
        return entry[1] if entry else None

    def setRowVisible(self, field: QWidget, visible: bool) -> None:
        row, _label = self._rows[field]
        set_animated_visible(row, visible, animated=self.parentWidget().isVisible())


class _ResponsiveFormRow(QObject):
    """Switch a field row between aligned columns and a readable narrow stack."""

    _LABEL_WIDTH = 112
    _MIN_FIELD_WIDTH = 160

    def __init__(
        self,
        row: QWidget,
        grid: QGridLayout,
        caption: QLabel,
        holder: QWidget,
        description: QLabel | None,
        field: QWidget,
    ) -> None:
        super().__init__(row)
        self._row = row
        self._grid = grid
        self._caption = caption
        self._holder = holder
        self._description = description
        self._field = field
        self._wide: bool | None = None
        row.installEventFilter(self)
        self._apply_mode()

    def eventFilter(self, watched, event) -> bool:
        if watched is self._row and event.type() in (QEvent.Resize, QEvent.Show):
            self._apply_mode()
        return False

    def _apply_mode(self) -> None:
        field_width = max(
            self._MIN_FIELD_WIDTH,
            self._field.minimumWidth(),
            self._field.minimumSizeHint().width(),
        )
        wide = self._row.width() >= self._LABEL_WIDTH + 16 + field_width
        if wide == self._wide:
            return
        self._wide = wide

        for widget in (self._caption, self._holder, self._description):
            if widget is not None:
                self._grid.removeWidget(widget)

        if wide:
            self._caption.setFixedWidth(self._LABEL_WIDTH)
            self._grid.setColumnMinimumWidth(0, self._LABEL_WIDTH)
            self._grid.addWidget(self._caption, 0, 0, Qt.AlignVCenter)
            self._grid.addWidget(self._holder, 0, 1)
            if self._description is not None:
                self._grid.addWidget(self._description, 1, 1)
            self._grid.setColumnStretch(0, 0)
            self._grid.setColumnStretch(1, 1)
        else:
            self._caption.setMinimumWidth(0)
            self._caption.setMaximumWidth(16777215)
            self._grid.setColumnMinimumWidth(0, 0)
            self._grid.addWidget(
                self._caption, 0, 0, 1, 2, Qt.AlignLeft | Qt.AlignTop
            )
            field_row = 1
            if self._description is not None:
                self._grid.addWidget(self._description, 1, 0, 1, 2)
                field_row = 2
            self._grid.addWidget(self._holder, field_row, 0, 1, 2)
            self._grid.setColumnStretch(0, 1)
            self._grid.setColumnStretch(1, 0)

        self._grid.invalidate()
        self._row.updateGeometry()


class _WrappedCardSizer(QObject):
    """把说明文字换行后的真实需要高度，同步成卡片高度。

    卡片的 Resize 事件先于子布局展开：标签此刻还是上一拍的旧宽度，直接拿它查
    `heightForWidth` 得到的是一拍前的高，说明文字就照着错误高度裁剪或撑空。
    于是分两拍：事件里先按当前值粗调，再挂一个 `QTimer.singleShot(0)` 等子布局
    把标签宽度落定，复核一次并按落定宽度把标签定高——高度总会收敛到真实值。
    """

    def __init__(self, card: SettingCard) -> None:
        super().__init__(card)
        controls = getattr(card, "_responsive_control_group", None)
        controls_height = controls.sizeHint().height() if controls is not None else 0
        self._base_height = max(card.height(), controls_height + _CARD_PADDING)
        self._updating = False
        self._pending = False
        card.installEventFilter(self)
        # 标签在卡片内部的布局里换宽时，卡片本身不一定收到 Resize/LayoutRequest；
        # 不监听标签宽度，标题会停在旧宽度算出的两行高度上。
        for label in (card.titleLabel, card.contentLabel):
            label.installEventFilter(self)

    def _update_control_placement(self, card: SettingCard) -> bool:
        body = getattr(card, "_responsive_body", None)
        layout = getattr(card, "_responsive_body_layout", None)
        controls = getattr(card, "_responsive_control_group", None)
        if body is None or layout is None or controls is None:
            return False

        available_width = max(0, body.width())
        controls_width = max(
            controls.minimumSizeHint().width(), controls.sizeHint().width()
        )
        wide = available_width >= 160 + controls_width + max(0, layout.spacing())
        direction = QBoxLayout.LeftToRight if wide else QBoxLayout.TopToBottom
        changed = layout.direction() != direction
        if changed:
            layout.setDirection(direction)
            layout.invalidate()
            layout.setAlignment(
                controls,
                Qt.AlignRight | Qt.AlignVCenter if wide else Qt.Alignment(),
            )
            card.vBoxLayout.setAlignment(Qt.AlignVCenter if wide else Qt.AlignTop)
            # 控件换到第二行时图标与标题对齐在顶部，不悬在两行中间。
            card.hBoxLayout.setAlignment(
                card.iconLabel, Qt.AlignLeft | (Qt.AlignVCenter if wide else Qt.AlignTop)
            )
            card.setProperty("stackedControls", not wide)
        return changed

    @staticmethod
    def _label_height(label: QLabel) -> int:
        if label.isHidden():
            return 0
        if label.textFormat() == Qt.RichText or (
            label.textFormat() == Qt.AutoText and Qt.mightBeRichText(label.text())
        ):
            return max(0, label.heightForWidth(max(1, label.width())))
        # 纯文本直接按字体量高：QLabel.heightForWidth() 会 expandedTo(minimumSize)，
        # 标签一旦被本类定成两行高，变宽后也量不回一行。
        margins = label.contentsMargins()
        extra = 2 * max(0, label.margin())
        width = max(1, label.width() - margins.left() - margins.right() - extra)
        flags = int(label.alignment()) | Qt.TextWordWrap
        rect = label.fontMetrics().boundingRect(0, 0, width, 1 << 20, flags, label.text())
        return rect.height() + margins.top() + margins.bottom() + extra

    def _apply(self, card: SettingCard) -> None:
        heights: list[int] = []
        for label in (card.titleLabel, card.contentLabel):
            if label.isHidden():
                continue
            text_height = self._label_height(label)
            if (label.minimumHeight(), label.maximumHeight()) != (text_height, text_height):
                label.setFixedHeight(text_height)
            heights.append(text_height)

        text_height = sum(heights)
        if len(heights) > 1:
            text_height += card.vBoxLayout.spacing() * (len(heights) - 1)
        needed_body_height = text_height

        body_layout = getattr(card, "_responsive_body_layout", None)
        controls = getattr(card, "_responsive_control_group", None)
        if body_layout is not None and controls is not None:
            if body_layout.direction() == QBoxLayout.TopToBottom:
                controls_width = max(1, controls.width())
                controls_layout = controls.layout()
                controls_height = controls.sizeHint().height()
                if controls_layout is not None and controls_layout.hasHeightForWidth():
                    controls_height = max(
                        controls_height,
                        controls_layout.heightForWidth(controls_width),
                    )
                needed_body_height += body_layout.spacing() + controls_height
            else:
                needed_body_height = max(
                    needed_body_height, controls.sizeHint().height()
                )

        height = max(self._base_height, needed_body_height + _CARD_PADDING)
        if height != card.height():
            card.setFixedHeight(height)

    def _settle(self) -> None:
        self._pending = False
        card = self.parent()
        if sip.isdeleted(self) or sip.isdeleted(card):
            return
        self._updating = True
        try:
            if self._update_control_placement(card):
                card.updateGeometry()
                self._pending = True
                QTimer.singleShot(0, self._settle)
            else:
                self._apply(card)
        finally:
            self._updating = False

    def eventFilter(self, watched, event) -> bool:
        card = self.parent()
        if watched is not card:
            # 只关心宽度变化；高度由本类 setFixedHeight 写入，跟着它走会自激。
            if (
                event.type() == QEvent.Resize
                and event.size().width() != event.oldSize().width()
                and not self._updating
                and not self._pending
            ):
                self._pending = True
                QTimer.singleShot(0, self._settle)
            return False
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest) and not self._updating:
            self._updating = True
            try:
                changed = self._update_control_placement(card)
                if not changed:
                    self._apply(card)
            finally:
                self._updating = False
            if not self._pending:
                self._pending = True
                QTimer.singleShot(0, self._settle)
        return False


def wrap_setting_card_text(card: SettingCard) -> None:
    """Give descriptions the available width instead of a narrow size-hint column.

    标签高度由 `_WrappedCardSizer` 按实际宽度定死（`setFixedHeight`），所以这里
    不再用逐条目 `AlignVCenter`——那会让 Qt 认条目自己的 sizeHint 旧值，反而
    和换行后的真实高度脱节。整块文字的垂直居中交给 hBoxLayout 对 vBoxLayout
    的 AlignVCenter（SettingCard 构造时已设好）。
    """
    for label in (card.titleLabel, card.contentLabel):
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    if not hasattr(card, "_responsive_body_layout"):
        # Custom cards (including the FFmpeg and component cards) keep the
        # caller's existing right-side control arrangement.
        card.hBoxLayout.setStretchFactor(card.vBoxLayout, 1)
        # Fluent 1.11.2 puts an expanding spacer after the description layout.
        for index in range(card.hBoxLayout.count()):
            item = card.hBoxLayout.itemAt(index)
            if item.spacerItem() and item.expandingDirections() & Qt.Horizontal:
                card.hBoxLayout.setStretch(index, 0)
    if not hasattr(card, "_wrapped_sizer"):
        card._wrapped_sizer = _WrappedCardSizer(card)


def setting_card(
    icon: FluentIconBase,
    title: str,
    content: str = "",
    *controls: QWidget,
    width: int | None = None,
) -> SettingCard:
    """返回一张右侧挂着 ``controls`` 的设置卡。

    说明可省略；只写单位、范围、生效时机或副作用。
    """
    card = SettingCard(icon, title, content)

    # Retain SettingCard and its public labels/layouts, but place the existing
    # text and controls in one body that can switch between a row and a stack.
    text_layout = card.vBoxLayout
    while card.hBoxLayout.count():
        item = card.hBoxLayout.takeAt(0)
        if item.layout() is text_layout:
            continue
        del item
    text_layout.setParent(None)

    body = QWidget(card)
    body.setObjectName("settingCardResponsiveBody")
    body.setMinimumWidth(0)
    body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    body_layout = QHBoxLayout(body)
    body_layout.setContentsMargins(0, 0, 0, 0)
    body_layout.setSpacing(12)
    body_layout.addLayout(text_layout, 1)

    control_group = None
    if controls:
        control_group = _SettingControlGroup(body)
        control_group.setObjectName("settingCardControlGroup")
        control_group.setMinimumWidth(0)
        control_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        control_layout = QHBoxLayout(control_group)
        control_layout.setContentsMargins(0, 0, 0, 0)
        control_layout.setSpacing(8)
        preferred_widths = []
        for control in controls:
            minimum, maximum = control.minimumWidth(), control.maximumWidth()
            if width is not None:
                preferred_widths.append(width)
                control.setMinimumWidth(0)
                control.setMaximumWidth(width)
            elif 0 < minimum < maximum:
                preferred_widths.append(minimum)
                control.setMinimumWidth(0)
            else:
                preferred_widths.append(control.sizeHint().width())
            if width is not None or 0 < minimum < maximum:
                policy = control.sizePolicy()
                policy.setHorizontalPolicy(QSizePolicy.Ignored)
                control.setSizePolicy(policy)
            control_layout.addWidget(control, 1 if width is not None else 0)
        control_group.preferred_width = sum(preferred_widths) + 8 * (len(controls) - 1)
        if width is not None:
            control_layout.addStretch(0)
        body_layout.addWidget(
            control_group, 0, Qt.AlignRight | Qt.AlignVCenter
        )

    # 上下留白放在卡片边距里：控件换行后正文区高度正好等于内容，
    # 留白不会被文字列吸收成标题与控件之间的空档。
    card.hBoxLayout.setContentsMargins(16, _CARD_PADDING // 2, 16, _CARD_PADDING // 2)
    card.hBoxLayout.setSpacing(0)
    card.hBoxLayout.setAlignment(Qt.AlignVCenter)
    card.hBoxLayout.addWidget(card.iconLabel, 0, Qt.AlignLeft)
    card.hBoxLayout.addSpacing(16)
    card.hBoxLayout.addWidget(body, 1)
    card._responsive_body = body
    card._responsive_body_layout = body_layout
    card._responsive_control_group = control_group
    for label in (card.titleLabel, card.contentLabel):
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        # Fluent 给标题与说明加了 AlignLeft：条目只取换行标签的 sizeHint 宽度，
        # 短说明也会被压成一两百像素的窄列提前折行。去掉对齐让文字占满文字列。
        text_layout.setAlignment(label, Qt.Alignment())
    card._wrapped_sizer = _WrappedCardSizer(card)
    QTimer.singleShot(0, card._wrapped_sizer._settle)
    return card
