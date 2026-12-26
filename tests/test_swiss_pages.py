from __future__ import annotations

import os
from pathlib import Path

import pytest
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QWidget,
)
from qfluentwidgets import ComboBox as FluentComboBox, EditableComboBox, Theme, qconfig

from gui.design_tokens import swiss_colors
from gui.fluent_theme import apply_fluent_theme
from gui.main_window import MainWindow


pytestmark = pytest.mark.serial


_PAGES = (
    ("workspace", "translationWorkspaceInterface"),
    ("transcribe", "whisperTranscribeInterface"),
    ("online", "onlineVideoInterface"),
    ("publish", "videoSubmissionInterface"),
    ("settings", "settingsInterface"),
)

_SOURCE_LINES = (
    "Quiet streets give neighbors time to talk.",
    "Trees soften the sound of the morning traffic.",
    "A small square makes room for a short pause.",
    "Wide sidewalks invite people to walk together.",
    "Warm light reaches the windows before sunset.",
    "Good city design begins with everyday life.",
)

_TRANSLATIONS = (
    "安静的街道，让邻里有时间交谈。",
    "树木减轻了清晨车流的声响。",
    "小广场为短暂休息留出空间。",
    "宽阔的人行道让人们一起步行。",
    "日落前，温暖的光线照进窗户。",
    "优秀的城市设计始于日常生活。",
)


def _host_palette(dark: bool) -> QPalette:
    background = QColor("#151619" if dark else "#ffffff")
    foreground = QColor("#ffffff" if dark else "#000000")
    palette = QPalette()
    for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
        for role in (QPalette.Window, QPalette.Base, QPalette.Button):
            palette.setColor(group, role, background)
        for role in (QPalette.Text, QPalette.WindowText, QPalette.ButtonText):
            palette.setColor(group, role, foreground)
        palette.setColor(group, QPalette.Highlight, QColor("#7b2cff"))
        palette.setColor(group, QPalette.HighlightedText, foreground)
    return palette


def _luminance(color: QColor) -> float:
    channels = []
    for channel in (color.red(), color.green(), color.blue()):
        value = channel / 255.0
        channels.append(value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(first: QColor, second: QColor) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _transparent_button_surface(button: QPushButton, group: QPalette.ColorGroup) -> QColor:
    ancestor = button.parentWidget()
    fallback = None
    while ancestor is not None:
        palette = ancestor.palette()
        if bool(ancestor.property("swissCard")):
            return palette.color(group, QPalette.Base)
        if fallback is None:
            fallback = palette.color(group, QPalette.Window)
        ancestor = ancestor.parentWidget()
    return fallback or button.palette().color(group, QPalette.Window)


def _palette_background_colors(palette, group, role):
    brush = palette.brush(group, role)
    gradient = brush.gradient()
    # QBrush.color() is not a gradient sample (Qt returns an unused black
    # brush color). Verify every actual color stop instead of that placeholder.
    return [color for _position, color in gradient.stops()] if gradient is not None else [brush.color()]


def _assert_control_contrast(widget: QWidget) -> None:
    enabled = widget.isEnabled()
    group = QPalette.Active if enabled else QPalette.Disabled
    palette = widget.palette()
    if isinstance(widget, QPushButton):
        foreground = palette.color(group, QPalette.ButtonText)
        if widget.isFlat() or "Transparent" in widget.metaObject().className():
            backgrounds = [_transparent_button_surface(widget, group)]
        else:
            backgrounds = _palette_background_colors(palette, group, QPalette.Button)
    elif isinstance(widget, QComboBox):
        foreground = palette.color(group, QPalette.ButtonText)
        backgrounds = _palette_background_colors(palette, group, QPalette.Button)
    else:
        foreground = palette.color(group, QPalette.Text)
        backgrounds = _palette_background_colors(palette, group, QPalette.Base)
        if (isinstance(widget, QLineEdit)
                and isinstance(widget.parentWidget(), (QAbstractSpinBox, QComboBox))):
            # The native editor is transparent so the spin/combo paints only
            # one fill. Its palette's transparent black is not the visible
            # background; verify the outer control's actual opaque fill.
            parent = widget.parentWidget()
            role = QPalette.Button if isinstance(parent, QComboBox) else QPalette.Base
            backgrounds = _palette_background_colors(parent.palette(), group, role)

    threshold = 4.5 if enabled else 3.0
    assert backgrounds
    for background in backgrounds:
        assert _contrast(foreground, background) >= threshold, (
            widget.metaObject().className(),
            widget.objectName(),
            foreground.name(),
            background.name(),
            "disabled" if not enabled else "enabled",
        )


def _assert_placeholder_contrast(widget: QWidget) -> None:
    placeholder = getattr(widget, "placeholderText", None)
    if not callable(placeholder) or not placeholder():
        return
    group = QPalette.Active if widget.isEnabled() else QPalette.Disabled
    palette = widget.palette()
    foreground = palette.color(group, QPalette.PlaceholderText)
    background = palette.color(group, QPalette.Base)
    threshold = 4.5 if widget.isEnabled() else 3.0
    assert _contrast(foreground, background) >= threshold, (
        widget.metaObject().className(),
        widget.objectName(),
        "placeholder",
        foreground.name(),
        background.name(),
    )


def _assert_combo_popup_contrast(control: QWidget, route: str) -> None:
    menu = None
    try:
        if isinstance(control, QComboBox):
            popup = control.view()
        else:
            menu = control._createComboMenu()
            menu.ensurePolished()
            popup = menu.view
            popup.ensurePolished()

        group = QPalette.Active if control.isEnabled() else QPalette.Disabled
        popup_palette = popup.palette()
        foreground = popup_palette.color(group, QPalette.Text)
        background = popup_palette.color(group, QPalette.Base)
        threshold = 4.5 if control.isEnabled() else 3.0
        assert _contrast(foreground, background) >= threshold, (
            route,
            control.objectName(),
            "combo popup",
            foreground.name(),
            background.name(),
        )
    finally:
        if menu is not None:
            menu.deleteLater()


def _maybe_capture(
    window: MainWindow,
    *,
    route: str,
    host_dark: bool,
    product_dark: bool,
) -> None:
    configured_dir = os.environ.get("VRF_UI_CAPTURE_DIR")
    if not configured_dir:
        return
    capture_dir = Path(configured_dir)
    if not capture_dir.is_absolute():
        pytest.fail("VRF_UI_CAPTURE_DIR must be an absolute path")
    capture_dir.mkdir(parents=True, exist_ok=True)
    icon_path = capture_dir / "icon-preview.png"
    assert window.windowIcon().pixmap(128, 128).save(str(icon_path)), (
        f"could not save {icon_path}"
    )

    host_name = "dark" if host_dark else "light"
    product_name = "dark" if product_dark else "light"
    image = window.grab()
    route_path = capture_dir / (
        f"{route}-host-{host_name}-product-{product_name}.png"
    )
    assert image.save(str(route_path)), f"could not save {route_path}"

    if host_dark != product_dark:
        alias = "desktop" if route == "workspace" else route
        alias_path = capture_dir / f"{alias}-{product_name}.png"
        assert image.save(str(alias_path)), f"could not save {alias_path}"


@pytest.mark.parametrize("host_dark", [False, True], ids=["host-light", "host-dark"])
@pytest.mark.parametrize(
    "product_theme", [Theme.LIGHT, Theme.DARK], ids=["product-light", "product-dark"]
)
def test_real_pages_remain_readable_across_host_and_product_themes(
    qapp, qtbot, monkeypatch, tmp_path, host_dark: bool, product_theme: Theme
) -> None:
    original_palette = QPalette(qapp.palette())
    original_theme = qconfig.themeMode.value
    product_dark = product_theme == Theme.DARK
    window = None

    monkeypatch.setattr(MainWindow, "_schedule_api_connection_check", lambda self: None)
    monkeypatch.setattr(MainWindow, "_queue_component_update_auto_check", lambda self: None)

    try:
        qapp.setPalette(_host_palette(host_dark))
        apply_fluent_theme(qapp, product_theme)
        window = MainWindow()
        qtbot.addWidget(window)
        # These palette contrast checks assume opaque surfaces. Actual alpha
        # compositing is covered by test_control_opacity and background UI tests.
        window.window_transparency_switch.setChecked(False)
        window.resize(1200, 850)
        window.show()
        QApplication.processEvents()

        rows = []
        for index, (source, translation) in enumerate(
            zip(_SOURCE_LINES, _TRANSLATIONS), start=1
        ):
            start_seconds = 7 * 60 + 42 + (index - 1) * 4
            end_seconds = start_seconds + 4

            def timestamp(seconds: int) -> str:
                hours, remainder = divmod(seconds, 3600)
                minutes, seconds = divmod(remainder, 60)
                return f"{hours:02d}:{minutes:02d}:{seconds:02d},000"

            rows.append(
                f"{index}\n{timestamp(start_seconds)} --> {timestamp(end_seconds)}\n{source}"
            )
        subtitle_path = tmp_path / "Quiet City.en.srt"
        subtitle_path.write_text("\n\n".join(rows) + "\n", encoding="utf-8")

        window.translation_controller._import_subtitle_paths([str(subtitle_path)], activate=True)
        qtbot.waitUntil(
            lambda: window.translation_controller._document is not None
            and window.translation_controller._document.path == str(subtitle_path)
            and len(window.translation_controller._document.subtitles) == 6
        )
        document = window.translation_controller._document
        subtitle_ids = tuple(subtitle.id for subtitle in document.subtitles)
        assert len(subtitle_ids) == 6
        settings = window.translation_controller._post_process_settings()
        expected_translations = {}
        for subtitle_id, translation in zip(subtitle_ids, _TRANSLATIONS):
            expected_translations[subtitle_id] = document.set_translation(
                subtitle_id, translation, settings
            )
        window.translation_controller._refresh_preview_rows(subtitle_ids)
        window.grab()
        QApplication.processEvents()
        splitter = window.workspace_page.workspace_splitter
        try:
            qtbot.waitUntil(
                lambda: window.workspace_page.progress_bar.visibleRegion()
                .boundingRect()
                .contains(window.workspace_page.progress_bar.rect())
            )
        except Exception as error:
            pytest.fail(
                "workspace controls did not settle: "
                f"splitter_sizes={splitter.sizes()}, "
                f"progress_geometry={window.workspace_page.progress_bar.geometry()}, "
                f"wait_error={error}",
                pytrace=False,
            )

        model = window.workspace_page.preview_model
        assert model.rowCount() == 6
        assert model.columnCount() == 4
        for row, subtitle in enumerate(document.subtitles):
            assert model.data(model.index(row, 0)) == subtitle.start.replace(",", ".")
            assert model.data(model.index(row, 1)) == subtitle.end.replace(",", ".")
            assert model.data(model.index(row, 2)) == subtitle.text
            assert model.data(model.index(row, 3)) == expected_translations[subtitle.id]

        product_text = QColor(swiss_colors().text)
        for role in (QPalette.Text, QPalette.WindowText):
            assert qapp.palette().color(QPalette.Active, role) == product_text

        page_objects = {
            "translationWorkspaceInterface": window.workspace_page,
            "whisperTranscribeInterface": window.whisper_transcribe_page,
            "onlineVideoInterface": window.online_video_page,
            "videoSubmissionInterface": window.bili_upload_page,
            "settingsInterface": window.settings_page,
        }
        assert len(page_objects) == 5

        visible_placeholder_found = False
        visible_combo_found = False
        for route, object_name in _PAGES:
            page = page_objects[object_name]
            assert page.objectName() == object_name
            window.switchTo(page)
            qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
            QApplication.processEvents()

            assert window.findChild(QWidget, "swissPageHeader") is None
            assert window.navigationInterface.widget(object_name).isSelected
            assert window.stackedWidget.geometry().top() == 0

            visible_controls = [
                widget
                for widget in window.findChildren(QWidget)
                if widget.isVisible()
                and isinstance(
                    widget,
                    (
                        QLineEdit,
                        QPlainTextEdit,
                        QTextEdit,
                        QAbstractSpinBox,
                        QComboBox,
                        FluentComboBox,
                        EditableComboBox,
                        QPushButton,
                    ),
                )
            ]
            assert visible_controls, route
            for control in visible_controls:
                _assert_control_contrast(control)
                if isinstance(control, (QLineEdit, QPlainTextEdit, QTextEdit)):
                    placeholder = getattr(control, "placeholderText", None)
                    if callable(placeholder) and placeholder():
                        visible_placeholder_found = True
                        _assert_placeholder_contrast(control)
                if isinstance(control, (QComboBox, FluentComboBox, EditableComboBox)):
                    visible_combo_found = True
                    _assert_combo_popup_contrast(control, route)

            QApplication.processEvents()
            _maybe_capture(
                window,
                route=route,
                host_dark=host_dark,
                product_dark=product_dark,
            )

        assert visible_placeholder_found
        assert visible_combo_found
    finally:
        if window is not None:
            window.close()
            QApplication.processEvents()
        if qconfig.themeMode.value != original_theme:
            apply_fluent_theme(qapp, original_theme)
        qapp.setPalette(original_palette)
        QApplication.processEvents()
