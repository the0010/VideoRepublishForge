"""Menu backgrounds remain readable even with fully transparent controls."""

import json
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QModelIndex, QPoint, Qt
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtWidgets import QApplication, QComboBox, QMenu, QWidget
from qfluentwidgets import ComboBox, Theme

from gui.fluent_theme import apply_local_qss, set_fluent_theme
from gui.main_window import MainWindow
from gui.translation_workspace_controller import TranslationWorkspaceController
from gui.theme_surfaces import control_color
from gui.translation_workspace_model import TranslationDocumentView
from tests.test_window_backdrop_ui import backdrop_ui, _show


pytestmark = pytest.mark.serial


class StripedHost(QWidget):
    def paintEvent(self, event):
        painter = QPainter(self)
        for x in range(0, self.width(), 4):
            painter.fillRect(x, 0, 4, self.height(),
                             QColor("white" if x % 8 else "black"))
        painter.end()


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("kind", ["native_menu", "fluent_combo", "native_combo"])
def test_popup_frost_covers_full_panel_without_painting_shadow_wrapper(
    qtbot, backdrop_ui, theme, kind,
):
    from gui.design_tokens import swiss_colors
    from tests.test_background_surfaces import _capture

    class SolidHost(QWidget):
        def paintEvent(self, event):
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor("#e04090"))

    set_fluent_theme(theme)
    host = SolidHost()
    qtbot.addWidget(host)
    host.setProperty("_vrfBackgroundActive", True)
    host.setProperty("_vrfControlOpacity", 0)
    host.setProperty("_vrfPopupBlurRadius", 24)
    host.setProperty("_vrfPopupOpacity", 85)
    host.resize(700, 650)
    apply_local_qss(host)
    host.show()
    QApplication.processEvents()
    items = ["0%", "25%", "50%", "70%", "85%", "90%", "100%", "Custom"]
    if kind == "native_menu":
        popup = QMenu(host)
        for text in items:
            popup.addAction(text)
        popup.setMinimumWidth(240)
        popup.popup(host.mapToGlobal(QPoint(60, 100)))
        target = popup
    else:
        combo = (ComboBox if kind == "fluent_combo" else QComboBox)(host)
        combo.addItems(items)
        combo.setGeometry(60, 60, 240, 36)
        combo.show()
        if kind == "fluent_combo":
            combo._showComboMenu()
            popup = combo.dropMenu
            popup.aniManager.ani.setCurrentTime(popup.aniManager.ani.duration())
            view = popup.view
        else:
            combo.showPopup()
            view = combo.view()
            popup = view.window()
        view.setCurrentIndex(QModelIndex())
        view.clearSelection()
        target = view.viewport()
    QApplication.processEvents()
    image = popup.grab().toImage()
    tint = QColor(swiss_colors().surface)
    alpha = control_color(target).alphaF()
    source = QColor("#e04090")
    expected = [round(s * (1 - alpha) + t * alpha)
                for s, t in zip(source.getRgb()[:3], tint.getRgb()[:3])]
    # Probe far beyond the blur's reduced working image, in both dimensions.
    for y in (12, target.height() // 2, target.height() - 12):
        point = target.mapTo(popup, QPoint(target.width() - 22, y))
        dpr = image.devicePixelRatio()
        actual = image.pixelColor(round(point.x() * dpr), round(point.y() * dpr))
        assert actual.alpha() == 255
        assert all(abs(a - e) <= 3 for a, e in zip(actual.getRgb()[:3], expected)), (
            kind, y, actual.getRgb(), expected,
        )
    if kind == "fluent_combo":
        # Only the faint drop shadow may occupy the wrapper's outer margin.
        assert image.pixelColor(image.width() // 2, 1).alpha() <= 5
    _capture(popup, f"popup-full-{kind}-{theme.value.lower()}.png")
    popup.close()
    host.close()


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("kind", ["native_menu", "fluent_combo", "native_combo"])
def test_popup_frost_blurs_only_backdrop_and_clears_cache(
    qtbot, backdrop_ui, theme, kind, monkeypatch,
):
    from gui.fluent_theme import _swiss_polish_filter
    from gui.window_background import WindowBackgroundImage
    from tests.test_background_surfaces import _capture

    set_fluent_theme(theme)
    host = StripedHost()
    qtbot.addWidget(host)
    host.setProperty("_vrfBackgroundActive", True)
    host.setProperty("_vrfControlOpacity", 0)
    host.setProperty("_vrfPopupBlurRadius", 24)
    host.setProperty("_vrfPopupOpacity", 85)
    host.resize(600, 400)
    apply_local_qss(host)
    host.show()
    QApplication.processEvents()
    calls = []
    real_blur = WindowBackgroundImage._frosted_image

    def blur(self, size, radius):
        calls.append(radius)
        return real_blur(self, size, radius)

    monkeypatch.setattr(WindowBackgroundImage, "_frosted_image", blur)
    if kind == "native_menu":
        popup = QMenu(host)
        popup.addAction("Readable menu")
        popup.addAction("Second option")
        popup.setMinimumWidth(240)
        popup.popup(host.mapToGlobal(QPoint(40, 80)))
        target = popup
    else:
        combo = (ComboBox if kind == "fluent_combo" else QComboBox)(host)
        combo.addItems(["Readable menu", "Second option"])
        combo.setGeometry(40, 40, 240, 36)
        combo.show()
        if kind == "fluent_combo":
            combo._showComboMenu()
            popup = combo.dropMenu
            popup.aniManager.ani.setCurrentTime(popup.aniManager.ani.duration())
            target = popup.view.viewport()
        else:
            combo.showPopup()
            target = combo.view().viewport()
            popup = target.window()
    QApplication.processEvents()
    assert control_color(target).alpha() == round(255 * .85)
    assert calls and all(value == 24 for value in calls)
    image = popup.grab().toImage()
    point = target.mapTo(popup, QPoint(target.width() - 22, 12))
    dpr = image.devicePixelRatio()
    samples = [image.pixelColor(round((point.x() + x) * dpr), round(point.y() * dpr))
               for x in range(8)]
    # Fully composited pixels replace overlapping background text and stripes.
    assert all(color.alpha() == 255 for color in samples), [c.getRgb() for c in samples]
    assert max(c.red() for c in samples) - min(c.red() for c in samples) < 12
    _capture(popup, f"popup-frost-{kind}-{theme.value.lower()}.png")
    before = len(calls)
    popup.grab()
    assert len(calls) == before
    host.setProperty("_vrfPopupBlurRadius", 0)
    assert control_color(target).alpha() == 0
    popup.close()
    QApplication.processEvents()
    assert popup not in _swiss_polish_filter._popup_frost._images
    host.close()


def test_frost_settings_commit_once_and_restore_full_snapshot(qtbot, backdrop_ui, monkeypatch):
    from subforge_app import user_settings

    window = MainWindow()
    _show(qtbot, window)
    saved = window._settings_store.load()
    saved["future_setting"] = {"keep": "value"}
    window._settings_store.save(saved)
    calls = []
    real_save = window._settings_store.save

    def save(data):
        calls.append(data)
        real_save(data)

    monkeypatch.setattr(window._settings_store, "save", save)
    window.window_popup_blur_spin.setValue(36)
    window.window_popup_opacity_spin.setValue(92)
    assert len(calls) == 2
    assert calls[-1]["future_setting"] == {"keep": "value"}
    complete = window._settings_store.load()
    assert json.loads(user_settings._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == complete
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt.window_popup_blur_spin.value() == 36
    assert rebuilt.window_popup_opacity_spin.value() == 92
    assert rebuilt.property("_vrfPopupBlurRadius") == 36
    assert rebuilt.property("_vrfPopupOpacity") == 92
    rebuilt.close()


def test_translation_cleanup_uses_completed_visible_tasks_only():
    views = [TranslationDocumentView(name, name + ".srt", status=status, visible=visible)
             for name, status, visible in (("done", "completed", True),
                                          ("active", "running", True),
                                          ("hidden", "completed", False))]
    calls = []
    stub = SimpleNamespace(
        _translation_session_manager=SimpleNamespace(list_document_views=lambda: views),
        _workspace_document_views=lambda: views,
        _window=SimpleNamespace(_close_requested=False), _translation_tasks=SimpleNamespace(closing=False),
        _forget_translation_documents=lambda ids, delete: calls.append((ids, delete)),
    )
    TranslationWorkspaceController._on_cleanup_completed_translation_tasks(stub)
    assert calls == [(("done",), False)]
