from __future__ import annotations

from PyQt5.QtCore import QRect
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QPushButton, QSizePolicy, QWidget

from gui.components.responsive_widgets import (
    ElidingLabel,
    ResponsiveComboBox,
    ResponsiveFlowLayout,
)


def test_responsive_combo_preserves_values_signals_and_tooltips(qtbot):
    combo = ResponsiveComboBox()
    qtbot.addWidget(combo)
    changes = QSignalSpy(combo.currentTextChanged)
    long_value = "原始完整中文 English value " * 60
    combo.addItem("短选项", userData={"id": 1})
    combo.addItem(long_value, userData={"id": 2})
    combo.setCurrentIndex(1)

    assert combo.currentText() == long_value
    assert combo.text() == long_value
    assert combo.itemText(1) == long_value
    assert combo.itemData(1) == {"id": 2}
    assert changes[-1][0] == long_value
    assert combo.toolTip() == long_value
    assert combo.sizeHint().width() <= 240
    assert combo.minimumSizeHint().width() == 0
    assert combo.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored

    combo.setCurrentIndex(0)
    assert combo.currentText() == "短选项"
    assert combo.toolTip() == "短选项"
    combo.setCurrentIndex(1)
    assert combo.currentText() == long_value
    assert combo.toolTip() == long_value

    combo.clear()
    assert combo.toolTip() == ""
    combo.setPlaceholderText("完整占位符")
    combo.setCurrentIndex(-1)
    assert combo.currentText() == ""
    assert combo.text() == "完整占位符"
    assert combo.toolTip() == "完整占位符"


def test_eliding_label_keeps_complete_text_without_a_text_sized_minimum(qtbot):
    label = ElidingLabel()
    qtbot.addWidget(label)
    value = "非常长的完整任务标题 English title " * 80
    label.setText(value)

    assert label.text() == value
    assert label.minimumSizeHint().width() == 0
    assert label.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored


def test_responsive_flow_layout_measures_and_wraps_unshown_children(qtbot):
    container = QWidget()
    qtbot.addWidget(container)
    layout = ResponsiveFlowLayout(
        container, horizontal_spacing=8, vertical_spacing=6
    )
    layout.setContentsMargins(0, 0, 0, 0)
    first = QPushButton("First")
    first.setFixedSize(120, 32)
    second = QPushButton("Second")
    second.setFixedSize(150, 36)
    layout.addWidget(first)
    layout.addWidget(second)

    assert not container.isVisible()
    assert not first.isHidden()
    assert not second.isHidden()
    assert layout.heightForWidth(300) == 36
    assert layout.heightForWidth(200) == 32 + 6 + 36
    assert layout.minimumSize().width() == 150
    assert layout.count() == 2
    assert layout.itemAt(0).widget() is first
    assert layout.itemAt(1).widget() is second

    second.hide()
    layout.invalidate()
    assert layout.heightForWidth(200) == 32
    assert layout.minimumSize().width() == 120
    assert layout.count() == 2
    assert layout.itemAt(0).widget() is first
    assert layout.itemAt(1).widget() is second

    second.show()
    layout.invalidate()
    assert layout.heightForWidth(300) == 36
    assert layout.heightForWidth(200) == 32 + 6 + 36


def _preset_row(qtbot):
    from qfluentwidgets import PushButton

    holder = QWidget()
    qtbot.addWidget(holder)
    layout = ResponsiveFlowLayout(holder, horizontal_spacing=8, vertical_spacing=6)
    layout.setContentsMargins(0, 0, 0, 0)
    combo = ResponsiveComboBox()
    combo.setMinimumWidth(180)
    combo.addItem("默认预设")
    buttons = [PushButton(text) for text in ("新建", "复制", "重命名", "删除")]
    for button in buttons:
        button.setMaximumWidth(80)
    layout.addWidget(combo)
    for button in buttons:
        layout.addWidget(button)
    return holder, layout, [combo, *buttons]


def test_flow_layout_keeps_an_ignored_policy_combo_clear_of_following_buttons(qtbot):
    """Ignored 横向策略的下拉框按自身提示宽度占位，后面的按钮不再叠到它上面。"""
    holder, layout, widgets = _preset_row(qtbot)
    combo = widgets[0]
    assert combo.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
    # QWidgetItem 对 Ignored 控件报 0 宽；布局按控件自身最小宽度与提示宽度计算。
    assert layout.itemAt(0).sizeHint().width() == 0
    assert layout.sizeHint().width() >= 180 + 4 * 8 + 4 * 40

    for width in (900, 600, 380):
        height = layout.heightForWidth(width)
        layout.setGeometry(QRect(0, 0, width, height))
        rects = [widget.geometry() for widget in widgets]
        for index, first in enumerate(rects):
            assert first.right() <= width, (width, index)
            assert first.bottom() < height, (width, index)
            for other in rects[index + 1:]:
                assert not first.intersects(other), (width, first, other)
        assert rects[0].width() >= 180 or rects[0].width() == width
        # 下一个控件不会落在下拉框内部。
        assert rects[1].x() >= rects[0].right() or rects[1].y() > rects[0].bottom()
    assert layout.heightForWidth(900) < layout.heightForWidth(380)
    # heightForWidth 与实际铺放用同一套宽度。
    layout.setGeometry(QRect(0, 0, 380, layout.heightForWidth(380)))
    assert max(widget.geometry().bottom() for widget in widgets) < layout.heightForWidth(380)


def test_flow_layout_never_lays_a_shrinkable_item_wider_than_the_row(qtbot):
    holder, layout, widgets = _preset_row(qtbot)
    widgets[0].setMinimumWidth(0)
    widgets[0].setMaximumWidth(10_000)
    widgets[0].addItem("很长的预设名称" * 20)
    widgets[0].setCurrentIndex(1)
    layout.setGeometry(QRect(0, 0, 150, layout.heightForWidth(150)))
    assert widgets[0].geometry().width() <= 150
    assert widgets[0].geometry().right() <= 150
