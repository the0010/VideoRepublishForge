from __future__ import annotations

import pytest
from PyQt5.QtCore import QPoint, QRect, Qt
from PyQt5.QtWidgets import (
    QApplication,
    QBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon

from gui.pages.components_settings_page import ComponentsSettingsPage
from gui.setting_cards import SettingForm, setting_card
from subforge_app.components import HealthState, ResolvedComponent, ResolutionSource
from subforge_app.components.catalog import COMPONENT_CATALOG


pytestmark = pytest.mark.serial


def _rect_in(widget: QWidget, parent: QWidget) -> QRect:
    return QRect(widget.mapTo(parent, QPoint(0, 0)), widget.size())


def test_setting_card_switches_layout_without_replacing_or_blurring_control(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    line_edit = QLineEdit()
    line_edit.setFixedWidth(220)
    line_edit.setText("preserved input")
    card = setting_card(
        FluentIcon.BRIGHTNESS,
        "响应式设置项",
        "这是一段较长的常驻说明文字，用来确认设置卡在宽度变化时仍然能够完整换行显示，并且不会遮挡右侧或下方的输入控件。",
        line_edit,
    )
    layout.addWidget(card)
    container.resize(720, 260)
    with qtbot.waitActive(container, timeout=2000):
        container.show()
    assert card.findChild(QLineEdit) is line_edit

    def geometry_is_set(width: int, stacked: bool) -> bool:
        title_rect = _rect_in(card.titleLabel, card)
        content_rect = _rect_in(card.contentLabel, card)
        control_rect = _rect_in(line_edit, card)
        expected_direction = (
            card._responsive_body_layout.direction()
            == QBoxLayout.TopToBottom
        )
        return (
            container.width() == width
            and card.width() == width
            and expected_direction == stacked
            and title_rect.width() > 0
            and content_rect.width() > 0
            and control_rect.width() == 220
            and card.rect().contains(title_rect)
            and card.rect().contains(content_rect)
            and card.rect().contains(control_rect)
            and card.titleLabel.height()
            >= card.titleLabel.heightForWidth(card.titleLabel.width())
            and card.contentLabel.height()
            >= card.contentLabel.heightForWidth(card.contentLabel.width())
            and (
                title_rect.top() <= content_rect.top() < control_rect.top()
                if stacked
                else control_rect.left() > content_rect.right()
            )
        )

    qtbot.waitUntil(lambda: geometry_is_set(720, False), timeout=2000)
    title_rect = _rect_in(card.titleLabel, card)
    content_rect = _rect_in(card.contentLabel, card)
    control_rect = _rect_in(line_edit, card)
    assert control_rect.left() > content_rect.right()
    line_edit.setFocus()
    assert line_edit.hasFocus()

    container.resize(360, 260)
    qtbot.waitUntil(lambda: geometry_is_set(360, True), timeout=2000)
    assert card.findChild(QLineEdit) is line_edit
    title_rect = _rect_in(card.titleLabel, card)
    content_rect = _rect_in(card.contentLabel, card)
    control_rect = _rect_in(line_edit, card)
    assert title_rect.top() <= content_rect.top() < control_rect.top()
    assert card.height() >= (
        card.titleLabel.height()
        + card.contentLabel.height()
        + line_edit.height()
        + card._responsive_body_layout.spacing()
    )
    assert line_edit.hasFocus()

    container.resize(720, 260)
    qtbot.waitUntil(lambda: geometry_is_set(720, False), timeout=2000)
    assert card.findChild(QLineEdit) is line_edit
    assert line_edit.text() == "preserved input"
    assert line_edit.hasFocus()
    assert _rect_in(line_edit, card).left() > _rect_in(card.contentLabel, card).right()


def test_setting_form_stacks_fields_and_restores_hidden_rows(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    form = SettingForm(container)
    field = QLineEdit()
    field.setMinimumWidth(200)
    field.setText("retained form value")
    form.addRow("较长的字段名称", field, "字段说明会在可用宽度不足时换行，并始终位于输入框附近。")
    row, caption = form._rows[field]
    description = next(
        label for label in row.findChildren(QLabel) if label is not caption
    )
    assert description is not None
    assert form.labelForField(field) is caption
    assert row.findChild(QLineEdit) is field
    container.resize(640, 320)
    with qtbot.waitActive(container, timeout=2000):
        container.show()

    def form_geometry_is_set(width: int, stacked: bool) -> bool:
        caption_rect = _rect_in(caption, row)
        field_rect = _rect_in(field, row)
        description_rect = _rect_in(description, row)
        return (
            row.width() == width - 32
            and field.isVisible()
            and field_rect.width() >= 200
            and row.rect().contains(caption_rect)
            and row.rect().contains(description_rect)
            and row.rect().contains(field_rect)
            and (
                caption_rect.top() < description_rect.top() < field_rect.top()
                if stacked
                else caption_rect.left() < field_rect.left()
                and description_rect.top() >= field_rect.bottom()
            )
        )

    qtbot.waitUntil(lambda: form_geometry_is_set(640, False), timeout=2000)
    field.setFocus()
    assert field.hasFocus()
    container.resize(280, 320)
    qtbot.waitUntil(lambda: form_geometry_is_set(280, True), timeout=2000)
    assert row.findChild(QLineEdit) is field
    assert field.text() == "retained form value"
    assert field.hasFocus()
    container.resize(640, 320)
    qtbot.waitUntil(lambda: form_geometry_is_set(640, False), timeout=2000)
    assert row.findChild(QLineEdit) is field
    assert field.text() == "retained form value"
    assert field.hasFocus()

    visible_height = form.sizeHint().height()
    container.hide()
    form.setRowVisible(field, False)
    assert row.isHidden()
    hidden_height = form.sizeHint().height()
    assert hidden_height < visible_height
    form.setRowVisible(field, True)
    assert not row.isHidden()
    assert form.sizeHint().height() == visible_height


def test_requested_control_width_yields_to_a_narrow_settings_column(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    field = QLineEdit("保留输入")
    card = setting_card(FluentIcon.ROBOT, "模型", "", field, width=520)
    layout.addWidget(card)
    container.resize(720, 220)
    container.show()
    qtbot.waitExposed(container)
    qtbot.waitUntil(lambda: field.width() == 520)
    container.resize(360, 220)
    qtbot.waitUntil(lambda: container.width() == 360
                    and card.rect().contains(_rect_in(field, card)))
    assert field.width() < 520
    assert field.text() == "保留输入"
    assert card.findChild(QLineEdit) is field
    container.resize(720, 220)
    qtbot.waitUntil(lambda: field.width() == 520)
    assert field.text() == "保留输入"


@pytest.mark.parametrize("width", [1100, 700, 480])
def test_ffmpeg_actions_fit_the_scroll_viewport_with_consistent_insets(qtbot, width):
    scroll = QScrollArea()
    qtbot.addWidget(scroll)
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    # Build the real header cards without starting component resolution workers.
    page = ComponentsSettingsPage(scroll, resolver=object(), defer_build=True)
    scroll.setWidget(page)
    scroll.resize(width, 300)
    with qtbot.waitActive(scroll, timeout=2000):
        scroll.show()
    QApplication.processEvents()

    card = page.ffmpeg_settings_card
    choose = page.global_ffmpeg_button
    reset = page.clear_global_ffmpeg_button
    choose_rect = QRect(choose.mapTo(card, QPoint(0, 0)), choose.size())
    reset_rect = QRect(reset.mapTo(card, QPoint(0, 0)), reset.size())
    assert card.width() <= scroll.viewport().width()
    assert scroll.horizontalScrollBar().maximum() == 0
    assert choose_rect.center().y() == reset_rect.center().y()
    assert reset_rect.left() - choose_rect.right() - 1 == 8
    assert card.width() - reset_rect.right() - 1 == 16
    assert card.rect().contains(choose_rect)
    assert card.rect().contains(reset_rect)
    for header in (page.component_updates_overview, card):
        label = header.contentLabel
        assert label.height() >= label.heightForWidth(label.width())

    choose.setFocus()
    qtbot.keyClick(choose, Qt.Key_Tab)
    assert reset.hasFocus()


@pytest.mark.parametrize("width", [1100, 800])
def test_speech_rows_share_whisper_action_order_and_right_inset(qtbot, width):
    scroll = QScrollArea()
    qtbot.addWidget(scroll)
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    page = ComponentsSettingsPage(scroll, resolver=object(), defer_build=True)
    page.build_chunk("whisper")
    for component_id, presenter in page._presenters.items():
        resolved = ResolvedComponent(
            spec=COMPONENT_CATALOG[component_id],
            source=ResolutionSource.MISSING,
            health=HealthState.MISSING,
        )
        page.rows[component_id].apply(presenter.apply_resolution(resolved))
    scroll.setWidget(page)
    scroll.resize(width, 850)
    scroll.show()
    QApplication.processEvents()
    baseline = page.rows["whisper-cpu"]
    for card in (*page.speech_model_rows.values(), *page.speech_runtime_rows.values()):
        assert card.width() <= scroll.viewport().width()
        assert card.width() - card.primary_button.geometry().right() - 1 == 16
        for name in ("version_selector", "import_button", "details_button", "primary_button"):
            control = getattr(card, name)
            assert card.rect().contains(control.geometry())
            assert control.x() == getattr(baseline, name).x()
    page.shutdown()


def test_setting_card_without_description_keeps_a_centered_readable_title(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    layout = QVBoxLayout(container)
    card = setting_card(FluentIcon.BRIGHTNESS, "无说明的设置项")
    layout.addWidget(card)
    container.resize(500, 180)
    container.show()
    qtbot.waitExposed(container)
    qtbot.waitUntil(lambda: card.height() >= 48 and abs(
        _rect_in(card.titleLabel, card).center().y() - card.rect().center().y()
    ) <= 1)
    assert card.contentLabel.isHidden()
    assert card.contentLabel.text() == ""
    assert card.titleLabel.text() == "无说明的设置项"


def test_setting_card_text_fills_its_column_and_recovers_one_line_height(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    layout = QVBoxLayout(container)
    control = QLineEdit()
    card = setting_card(
        FluentIcon.SCROLL, "附带的上下文条数", "前后各附带的字幕条数；0 为不附带", control, width=170
    )
    layout.addWidget(card)
    container.resize(200, 220)
    container.show()
    qtbot.waitExposed(container)
    line = card.titleLabel.fontMetrics().height()
    qtbot.waitUntil(lambda: card.contentLabel.height() > line * 1.5)

    container.resize(900, 220)
    description = card.contentLabel

    def settled_on_one_line():
        state = (card.width(), card.titleLabel.size(), description.size(), line,
                 description.fontMetrics().height())
        # CJK 回退字体的字形框比名义行高略高，按“不足 1.5 行”判断为单行。
        assert card.titleLabel.height() < line * 1.5, state
        assert description.height() < description.fontMetrics().height() * 1.5, state

    qtbot.waitUntil(settled_on_one_line)
    assert description.width() >= description.fontMetrics().horizontalAdvance(description.text())
    assert card.titleLabel.width() == description.width()
    assert card.rect().contains(_rect_in(control, card))
