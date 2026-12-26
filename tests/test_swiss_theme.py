from __future__ import annotations

import gc

import pytest
from PyQt5 import sip
from PyQt5.QtCore import QEvent, QRect, Qt
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QAction,
    QLineEdit as NativeLineEdit,
    QListWidget,
    QPushButton as NativePushButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import ComboBox, LineEdit, PrimaryPushButton, Theme, qconfig

from core.subtitles import PostProcessSettings, SubtitleDocument
from gui import fluent_theme as theme_module
from gui.design_tokens import swiss_colors
from gui.fluent_theme import (
    apply_fluent_theme,
    apply_local_qss,
    apply_primary_button_style,
    set_fluent_accent_color,
)
from gui.subtitle_table import (
    COL_END,
    COL_SOURCE,
    COL_START,
    COL_TRANSLATION,
    SubtitlePreviewTable,
    SubtitleTableModel,
)
from subforge_app.srt_parser import Subtitle


@pytest.mark.serial
@pytest.mark.parametrize("initial_gc_enabled", [True, False])
def test_accent_refresh_defers_widget_collection_until_style_snapshot_is_complete(qapp, qtbot, monkeypatch, initial_gc_enabled):
    """Qt destruction must not remove Fluent registrations during their snapshot."""
    manager = theme_module.styleSheetManager
    previous_theme = theme_module.qconfig.themeMode.value
    previous_light = theme_module.get_accent_color()
    was_enabled = gc.isenabled()
    threshold = gc.get_threshold()
    if initial_gc_enabled:
        gc.enable()
    else:
        gc.disable()
    victim = PrimaryPushButton("Collectible")
    survivor = PrimaryPushButton("Keep styled")
    qtbot.addWidget(survivor)
    apply_primary_button_style(survivor)
    original_items = manager.items
    destroyed = []
    snapshot_collections = []

    class WidgetCycle:
        def __init__(self):
            self.cycle = self

        def __del__(self):
            if not sip.isdeleted(victim):
                sip.delete(victim)
            destroyed.append(True)

    def items_with_collection_pressure():
        enabled = gc.isenabled()
        gc.disable()
        try:
            items = iter(original_items())
            first = next(items)
            # Queue cyclic garbage after the weak dictionary iterator is active.
            cycle = WidgetCycle()
            del cycle
            gc.set_threshold(1, 1, 1)
            if enabled:
                gc.enable()
            pressure = [{"allocation": []} for _ in range(64)]
            snapshot_collections.append(bool(destroyed))
            yield first
            yield from items
            del pressure
        finally:
            gc.set_threshold(*threshold)

    try:
        apply_fluent_theme(qapp, Theme.LIGHT)
        with monkeypatch.context() as patch:
            patch.setattr(manager, "items", items_with_collection_pressure)
            set_fluent_accent_color("#13579b")
        assert gc.isenabled() == initial_gc_enabled
        assert snapshot_collections == [False]
        survivor.grab()
        assert "background-color: #13579b" in survivor.styleSheet()
        gc.collect()
        assert destroyed and sip.isdeleted(victim)
    finally:
        gc.set_threshold(*threshold)
        gc.collect()
        if not sip.isdeleted(victim):
            sip.delete(victim)
        apply_fluent_theme(qapp, previous_theme, accent_color=previous_light)
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


@pytest.mark.serial
@pytest.mark.parametrize("raise_after_delete", [False, True])
@pytest.mark.parametrize("delete_before_initialization", [False, True])
def test_swiss_style_initialization_survives_deleted_widgets(
    qapp, monkeypatch, raise_after_delete, delete_before_initialization
):
    deleted = ComboBox()
    combo = ComboBox()
    for widget in (deleted, combo):
        widget.setProperty("_swissStyleRegistered", False)
    if delete_before_initialization:
        sip.delete(deleted)
    monkeypatch.setattr(QApplication, "allWidgets", lambda _app: [combo, deleted])

    def delete_during_registration(widget, _builder, _registered_property):
        sip.delete(widget)
        if not sip.isdeleted(deleted):
            sip.delete(deleted)
        if raise_after_delete:
            raise RuntimeError("widget was deleted during registration")

    monkeypatch.setattr(theme_module, "_register_dynamic_style", delete_during_registration)
    try:
        theme_module._install_swiss_widget_styles(qapp)
        assert sip.isdeleted(combo)
    finally:
        if not sip.isdeleted(combo):
            sip.delete(combo)
        if not sip.isdeleted(deleted):
            sip.delete(deleted)


def test_dynamic_style_handles_destroyed_receiver(qapp, monkeypatch):
    combo = ComboBox()
    source = theme_module._DynamicWidgetStyleSheet(combo, lambda _widget, _dark: "probe")
    monkeypatch.setattr(theme_module, "addStyleSheet", lambda widget, _source: sip.delete(widget))
    try:
        theme_module._register_dynamic_style(combo, lambda _widget, _dark: "probe", "_reviewRegistered")
        assert sip.isdeleted(combo)
        assert source.content() == ""
    finally:
        if not sip.isdeleted(combo):
            sip.delete(combo)


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_open_subtitle_editor_refreshes_accent_without_losing_text(qapp, qtbot, theme):
    from gui.design_tokens import get_accent_color
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    host = QWidget()
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    table = SubtitlePreviewTable(host)
    layout.addWidget(table)
    model = SubtitleTableModel(table)
    table.setModel(model)
    document, settings = _complete_document()
    model.set_document(document, settings)
    host.resize(1000, 160)
    try:
        apply_fluent_theme(qapp, theme, accent_color="#cd3e28")
        apply_local_qss(host)
        host.show()
        QApplication.processEvents()
        index = model.index(0, COL_TRANSLATION)
        table.edit(index)
        QApplication.processEvents()
        editor = table.findChild(NativeLineEdit)
        assert editor is not None
        editor.setText("保留正在编辑的文本")
        editor.setSelection(2, 4)
        before_selection = editor.selectedText()
        set_fluent_accent_color("#2563eb")
        QApplication.processEvents()
        editor.grab()
        expected = swiss_colors(theme == Theme.DARK)
        assert f"border: 1px solid {expected.accent}" in editor.styleSheet()
        assert editor.focusedBorderColor().name() == expected.accent
        assert editor.text() == "保留正在编辑的文本"
        assert editor.selectedText() == before_selection
    finally:
        host.close()
        apply_fluent_theme(qapp, previous_theme, accent_color=previous_accent)


@pytest.mark.parametrize("raise_after_delete", [False, True])
def test_swiss_polish_filter_consumes_event_when_registration_deletes_widget(
    qapp, monkeypatch, raise_after_delete
) -> None:
    combo = ComboBox()
    combo.setProperty("_swissStyleRegistered", False)
    combo.setProperty("_swissPolishGuard", False)
    event_filter = theme_module._SwissPolishFilter()
    registered_widgets = []

    def delete_during_registration(widget, _builder, _registered_property):
        registered_widgets.append(widget)
        sip.delete(widget)
        if raise_after_delete:
            raise RuntimeError("widget was deleted during registration")

    monkeypatch.setattr(theme_module, "_register_dynamic_style", delete_during_registration)
    try:
        assert event_filter.eventFilter(combo, QEvent(QEvent.Polish)) is True
        assert registered_widgets == [combo]
        assert sip.isdeleted(combo)
    finally:
        if not sip.isdeleted(combo):
            sip.delete(combo)


def test_swiss_polish_filter_clears_guard_for_surviving_widget(qapp, monkeypatch) -> None:
    combo = ComboBox()
    combo.setProperty("_swissStyleRegistered", False)
    combo.setProperty("_swissPolishGuard", False)
    event_filter = theme_module._SwissPolishFilter()
    registered_widgets = []

    def register(widget, _builder, _registered_property):
        registered_widgets.append(widget)

    monkeypatch.setattr(theme_module, "_register_dynamic_style", register)
    try:
        assert event_filter.eventFilter(combo, QEvent(QEvent.Polish)) is False
        assert registered_widgets == [combo]
        assert not sip.isdeleted(combo)
        assert combo.property("_swissPolishGuard") is False
    finally:
        if not sip.isdeleted(combo):
            sip.delete(combo)


def test_swiss_polish_guard_covers_reentrant_accent_setter(qapp, monkeypatch) -> None:
    combo = ComboBox()
    combo.setProperty("_swissStyleRegistered", False)
    combo.setProperty("_swissPolishGuard", False)
    event_filter = theme_module._SwissPolishFilter()
    accents = []
    registrations = []

    def apply_reentrant_accent(widget):
        accents.append(widget)
        assert widget.property("_swissPolishGuard") is True
        # A public Fluent setter can synchronously deliver another Polish while
        # processing the first one. Exercise that same nested filter entry.
        assert event_filter.eventFilter(widget, QEvent(QEvent.Polish)) is False
        return True

    def register(widget, _builder, _registered_property):
        registrations.append(widget)

    monkeypatch.setattr(theme_module, "apply_accent_control_colors", apply_reentrant_accent)
    monkeypatch.setattr(theme_module, "_register_dynamic_style", register)
    try:
        assert event_filter.eventFilter(combo, QEvent(QEvent.Polish)) is False
        assert accents == registrations == [combo]
        assert combo.property("_swissPolishGuard") is False
    finally:
        if not sip.isdeleted(combo):
            sip.delete(combo)


def _set_hostile_palette(app: QApplication, dark: bool) -> None:
    palette = QPalette()
    background = QColor("#111317" if dark else "#fdfcf8")
    surface = QColor("#030507" if dark else "#ffffff")
    text = QColor("#fffdf8" if dark else "#050709")
    selection = QColor("#6733a8" if dark else "#20b6d2")
    for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
        palette.setColor(group, QPalette.Window, background)
        palette.setColor(group, QPalette.Base, surface)
        palette.setColor(group, QPalette.AlternateBase, background)
        palette.setColor(group, QPalette.WindowText, text)
        palette.setColor(group, QPalette.Text, text)
        palette.setColor(group, QPalette.Button, surface)
        palette.setColor(group, QPalette.ButtonText, text)
        palette.setColor(group, QPalette.Highlight, selection)
        palette.setColor(group, QPalette.HighlightedText, text)
        palette.setColor(group, QPalette.PlaceholderText, text)
    app.setPalette(palette)


def _color_count(image, rect: QRect, color: str, tolerance: int = 32) -> int:
    target = QColor(color)
    count = 0
    for y in range(max(0, rect.top()), min(image.height(), rect.bottom() + 1)):
        for x in range(max(0, rect.left()), min(image.width(), rect.right() + 1)):
            pixel = image.pixelColor(x, y)
            distance = (
                abs(pixel.red() - target.red())
                + abs(pixel.green() - target.green())
                + abs(pixel.blue() - target.blue())
            )
            if distance <= tolerance:
                count += 1
    return count


def _near_color_at(image, x: int, y: int, color: str, tolerance: int = 5) -> bool:
    pixel = image.pixelColor(x, y)
    target = QColor(color)
    return (
        abs(pixel.red() - target.red()) <= tolerance
        and abs(pixel.green() - target.green()) <= tolerance
        and abs(pixel.blue() - target.blue()) <= tolerance
    )


def _sample_cell_background(table: SubtitlePreviewTable, row: int, column: int) -> str:
    image = table.viewport().grab().toImage()
    rect = table.visualRect(table.model().index(row, column))
    return image.pixelColor(rect.right() - 6, rect.bottom() - 5).name()


def _complete_document() -> tuple[SubtitleDocument, PostProcessSettings]:
    settings = PostProcessSettings(preserve_model_linebreaks=True)
    subtitles = [
        Subtitle(1, "00:00:01,000", "00:00:02,400", "你好，完整原文 source"),
        Subtitle(2, "00:00:02,400", "00:00:04,000", "第二条字幕 original"),
    ]
    document = SubtitleDocument(subtitles=subtitles)
    document.set_translation(1, "你好，完整译文 translated", settings)
    document.set_translation(2, "第二条译文 translation", settings)
    return document, settings


@pytest.mark.serial
@pytest.mark.parametrize("host_dark", [False, True], ids=["host-light", "host-dark"])
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK], ids=["product-light", "product-dark"])
def test_swiss_preview_uses_product_colors_over_host_palette(qtbot, host_dark, theme):
    app = QApplication.instance()
    previous_theme = qconfig.themeMode.value
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    table = SubtitlePreviewTable(host)
    layout.addWidget(table)
    model = SubtitleTableModel(table)
    document, settings = _complete_document()
    table.setModel(model)
    model.set_document(document, settings)
    host.resize(1000, 112)
    qtbot.addWidget(host)

    dark = theme == Theme.DARK
    expected = swiss_colors(dark)
    try:
        _set_hostile_palette(app, host_dark)
        apply_fluent_theme(app, theme)
        apply_local_qss(host)
        host.show()
        QApplication.processEvents()

        assert app.palette().color(QPalette.Active, QPalette.Window).name() == expected.background
        assert app.palette().color(QPalette.Inactive, QPalette.Base).name() == expected.surface
        assert app.palette().color(QPalette.Disabled, QPalette.Text).name() == expected.muted
        for row in range(2):
            for column in (COL_SOURCE, COL_TRANSLATION):
                index = model.index(row, column)
                assert model.data(index, Qt.ItemDataRole.ForegroundRole) is None
                assert model.data(index, Qt.ItemDataRole.BackgroundRole) is None

        image = table.viewport().grab().toImage()
        for column in (COL_SOURCE, COL_TRANSLATION):
            rect = table.visualRect(model.index(0, column))
            assert _color_count(image, rect.adjusted(0, 0, -20, -2), expected.text) >= 3
            assert _sample_cell_background(table, 0, column) == expected.surface
        for column in (COL_START, COL_END):
            rect = table.visualRect(model.index(0, column))
            assert _color_count(image, rect.adjusted(0, 0, -4, -2), expected.muted) >= 2

        table.selectRow(0)
        table.updateSelectedRows()
        QApplication.processEvents()
        assert _sample_cell_background(table, 0, COL_SOURCE) == expected.selected
        selected_image = table.viewport().grab().toImage()
        selected_rect = table.visualRect(model.index(0, COL_SOURCE))
        assert _color_count(selected_image, selected_rect, expected.text) >= 3

        table.clearSelection()
        table.scrollTo(model.index(1, COL_SOURCE))
        QApplication.processEvents()
        table.delegate.setHoverRow(1)
        table.viewport().update()
        QApplication.processEvents()
        assert _sample_cell_background(table, 1, COL_TRANSLATION) == expected.hover

        table.delegate.setHoverRow(-1)
        table.setEnabled(False)
        table.viewport().update()
        QApplication.processEvents()
        assert _sample_cell_background(table, 1, COL_SOURCE) == expected.hover
        disabled_image = table.viewport().grab().toImage()
        disabled_rect = table.visualRect(model.index(1, COL_SOURCE))
        assert _color_count(disabled_image, disabled_rect, expected.muted) >= 3

        table.setEnabled(True)
        table.scrollTo(model.index(1, COL_TRANSLATION))
        table.selectRow(1)
        table.updateSelectedRows()
        index = model.index(1, COL_TRANSLATION)
        table.setCurrentIndex(index)
        table.edit(index)
        QApplication.processEvents()
        editor = table.findChild(NativeLineEdit)
        assert editor is not None
        editor.setText("可编辑完整中文和 English translation")
        editor.selectAll()
        editor.setFocus()
        QApplication.processEvents()

        editor_image = editor.grab().toImage()
        assert _color_count(editor_image, editor.rect(), expected.selected) >= 2
        assert _color_count(editor_image, editor.rect(), expected.text) >= 2
        editor_text = editor.text()
        selected_rows = table.selected_rows()
        current_index = table.currentIndex()
        scroll_bar = table.verticalScrollBar()
        if scroll_bar.maximum() > 0:
            scroll_bar.setValue(scroll_bar.maximum())
        scroll_value = scroll_bar.value()

        apply_fluent_theme(app, Theme.DARK if not dark else Theme.LIGHT)
        QApplication.processEvents()
        assert table.selected_rows() == selected_rows
        assert table.currentIndex() == current_index
        assert scroll_bar.value() == scroll_value
        assert editor.text() == editor_text
        next_colors = swiss_colors(not dark)
        refreshed_editor_image = editor.grab().toImage()
        assert _color_count(refreshed_editor_image, editor.rect(), next_colors.selected) >= 2
        assert _color_count(refreshed_editor_image, editor.rect(), next_colors.text) >= 2

        qtbot.keyClick(editor, Qt.Key.Key_Return)
        QApplication.processEvents()
        assert model.data(index, Qt.ItemDataRole.DisplayRole) == "可编辑完整中文和 English translation"
    finally:
        host.close()
        apply_fluent_theme(app, previous_theme)


def _luminance(hex_color: str) -> float:
    values = [int(hex_color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in values]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def _contrast(foreground: str, background: str) -> float:
    first, second = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (first + 0.05) / (second + 0.05)


def _assert_widget_pair(widget, foreground: str, background: str) -> None:
    image = widget.grab().toImage()
    rect = image.rect()
    assert _color_count(image, rect, background) >= 4
    assert _color_count(image, rect, foreground) >= 2


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK], ids=["light", "dark"])
def test_swiss_native_and_fluent_controls_have_paired_colors(qtbot, theme):
    app = QApplication.instance()
    previous_theme = qconfig.themeMode.value
    host = QWidget()
    layout = QVBoxLayout(host)
    native_line = NativeLineEdit("native input", host)
    fluent_line = LineEdit(host)
    fluent_line.setText("Fluent 输入")
    native_combo = QComboBox(host)
    native_combo.addItems(["原生选项", "Second option"])
    fluent_combo = ComboBox(host)
    fluent_combo.addItems(["Fluent 选项", "Second option"])
    native_list = QListWidget(host)
    native_list.addItems(["原生列表文本", "Second row"])
    native_button = NativePushButton("Native action", host)
    primary_button = PrimaryPushButton("Primary action", host)
    apply_primary_button_style(primary_button)
    for widget in (
        native_line,
        fluent_line,
        native_combo,
        fluent_combo,
        native_list,
        native_button,
        primary_button,
    ):
        layout.addWidget(widget)
    host.resize(440, 420)
    qtbot.addWidget(host)

    dark = theme == Theme.DARK
    colors = swiss_colors(dark)
    try:
        _set_hostile_palette(app, not dark)
        apply_fluent_theme(app, theme)
        apply_local_qss(host)
        host.show()
        QApplication.processEvents()

        for line in (native_line, fluent_line):
            _assert_widget_pair(line, colors.text, colors.surface)
            line.setFocus()
            QApplication.processEvents()
            _assert_widget_pair(line, colors.text, colors.surface)
            line.clearFocus()
            line.setDisabled(True)
            QApplication.processEvents()
            _assert_widget_pair(line, colors.muted, colors.hover)
            line.setEnabled(True)

        _assert_widget_pair(native_combo, colors.text, colors.surface)
        _assert_widget_pair(fluent_combo, colors.text, colors.surface)
        native_combo.showPopup()
        QApplication.processEvents()
        popup_image = native_combo.view().viewport().grab().toImage()
        assert _color_count(popup_image, popup_image.rect(), colors.surface) >= 4
        assert _color_count(popup_image, popup_image.rect(), colors.text) >= 2
        native_combo.hidePopup()

        fluent_menu = fluent_combo._createComboMenu()
        fluent_menu.addAction(QAction("Fluent popup item", fluent_menu))
        fluent_menu.setDefaultAction(fluent_menu.actions()[0])
        fluent_menu.show()
        QApplication.processEvents()
        fluent_popup_image = fluent_menu.view.viewport().grab().toImage()
        assert _color_count(fluent_popup_image, fluent_popup_image.rect(), colors.selected) >= 2
        assert _color_count(fluent_popup_image, fluent_popup_image.rect(), colors.text) >= 2
        fluent_menu.close()

        list_image = native_list.viewport().grab().toImage()
        assert _color_count(list_image, list_image.rect(), colors.surface) >= 4
        assert _color_count(list_image, list_image.rect(), colors.text) >= 2

        for button, foreground, background in (
            (native_button, colors.text, colors.surface),
            (primary_button, colors.on_accent, colors.accent),
        ):
            _assert_widget_pair(button, foreground, background)
            button.setFocus()
            QApplication.processEvents()
            focused_background = colors.hover if button is native_button else background
            _assert_widget_pair(button, foreground, focused_background)
            button.clearFocus()
            button.setDisabled(True)
            QApplication.processEvents()
            _assert_widget_pair(button, colors.muted, colors.hover)
            button.setEnabled(True)

        assert _contrast(colors.text, colors.surface) >= 4.5
        assert _contrast(colors.on_accent, colors.accent) >= 4.5
    finally:
        host.close()
        apply_fluent_theme(app, previous_theme)
