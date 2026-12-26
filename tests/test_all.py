from __future__ import annotations

import argparse
import ast
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from collections import deque
from dataclasses import replace
from io import StringIO
from pathlib import Path

import pytest
from PyQt5.QtCore import (
    Qt,
    QEvent,
    QItemSelectionModel,
    QMimeData,
    QPointF,
    QObject,
    QProcess,
    QRect,
    QThread,
    QUrl,
    pyqtSignal as Signal,
)
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QCloseEvent,
    QGuiApplication,
    QKeyEvent,
    QTextCursor,
)
from PyQt5.QtWidgets import (
    QApplication,
    QGroupBox,
    QHeaderView,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QWidget,
)
from qfluentwidgets import ComboBox, EditableComboBox, Theme, qconfig

from core.llm.client import LLMClient
from core.llm.types import APIConfig, APIError, RequestOptions, TranslationStoppedError
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.line_splitter import EMPTY_PLACEHOLDER
from subforge_app.progress_events import PHASE_RUNNING, TranslationProgress
from gui.ansi_log import append_ansi_lines, append_ansi_log
from gui.fluent_theme import DARK_QSS, LIGHT_QSS, apply_fluent_theme
from gui.glossary_dialog import GlossaryDialog
from gui.main_window import MainWindow, default_ui_settings
from gui.progress_reducer import ProgressReducer
import gui.main_window as main_window_module
import gui.translation_workspace_controller as controller_module
from gui.translation_workspace_controller import TranslationWorkspaceController
from gui.subtitle_table import (
    COL_END,
    COL_SOURCE,
    COL_START,
    COL_TRANSLATION,
    COLUMN_COUNT,
    SubtitleItemDelegate,
    SubtitlePreviewTable,
    SubtitleTableModel,
)
from gui.native_title_bar import _to_colorref
from gui.proper_noun_dialog import ProperNounDialog
from gui.api_settings_form import ApiSettingsForm
from gui.pages.components_settings_page import ComponentsSettingsPage
from gui.pages.online_video_page import SubtitleHandoff
from gui.term_table_dialog import TermTableDialog
from gui.pages.whisper_transcribe_page import (
    WhisperTranscribePage,
    _MAX_RETAINED_JOB_LOGS,
)
import gui.pages.whisper_transcribe_page as whisper_page_module
from gui.worker import BatchExportWorker, BatchTranslateWorker, TranslateWorker, normalize_path
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager
from core.subtitles.model import TranslationInput
from core.terms.matching import Rule, apply_post_replacements
from subforge_app.srt_parser import parse
from subforge_app.translator import CTX_REVISION_DISABLED, TranslateConfig
from subforge_app.validator import validate
from whisper_transcribe.timestamp_repair import (
    TimestampRepairSettings,
    estimate_text_duration_ms,
    repair_srt_timestamps,
)
from whisper_transcribe.config import (
    DEFAULT_SRT_POSTPROCESS,
    DEFAULT_VAD,
    DEFAULT_WHISPER_CLI,
    load_params,
)
from whisper_transcribe.cli import build_parser
from whisper_transcribe import errors
from subforge_app.user_settings import UserSettingsStore
from whisper_transcribe.paths import resolve_model
from whisper_transcribe.transcriber import (
    _build_vad_args,
    _dedupe,
    _preprocess_audio,
    _resolve_output,
    transcribe,
)
from tests.translation_harness import translation_with_producers, translation_workspace
from tests.support import (TEST_QSETTINGS_ORG, test_qsettings as QSettings,
                           save_glossary_fixture, discard_unsaved_glossary_fixture)

_MINIMAL_SRT = (
    "1\n"
    "00:00:00,000 --> 00:00:02,000\n"
    "Hello\n\n"
    "2\n"
    "00:00:02,000 --> 00:00:04,000\n"
    "World\n\n"
)


def _isolate_ui_settings(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", tmp_path / "ui_settings.json")
    QSettings("SubForgeTest", "UserSettingsTest").clear()


def _monitor_test_page(monkeypatch) -> WhisperTranscribePage:
    """Build a monitor-only page without starting the unrelated orphan sweep."""
    monkeypatch.setattr(
        WhisperTranscribePage,
        "_start_orphan_temp_sweep_async",
        lambda _page: None,
    )
    return WhisperTranscribePage()


@pytest.fixture(autouse=True)
def isolated_whisper_background_tasks(request, monkeypatch):
    """Keep ordinary widget/queue checks independent of host tools and threads."""
    if request.node.get_closest_marker("serial") is not None:
        return
    monkeypatch.setattr(
        WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda _page: None
    )
    monkeypatch.setattr(
        WhisperTranscribePage, "_probe_metadata_async", lambda _page, _path: None
    )


@pytest.mark.serial
def test_preprocess_drains_ffmpeg_stderr(monkeypatch):
    original_popen = subprocess.Popen
    child_code = (
        "import pathlib, sys; "
        "sys.stderr.buffer.write(b'x' * 131072); "
        "pathlib.Path(sys.argv[1]).write_bytes(b'RIFF')"
    )

    def start_fake_ffmpeg(command, **kwargs):
        return original_popen(
            [sys.executable, "-c", child_code, command[-1]], **kwargs
        )

    monkeypatch.setattr("whisper_transcribe.transcriber.subprocess.Popen", start_fake_ffmpeg)
    output = _preprocess_audio("input.mkv", "ffmpeg", timeout=2)
    try:
        assert Path(output).read_bytes() == b"RIFF"
    finally:
        Path(output).unlink(missing_ok=True)


@pytest.fixture
def isolated_main_window(qtbot, monkeypatch, tmp_path):
    _isolate_ui_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "MainWindowTest")
    QSettings("SubForgeTest", "MainWindowTest").clear()
    window = MainWindow()
    qtbot.addWidget(window, before_close_func=discard_unsaved_glossary_fixture)
    yield window
    discard_unsaved_glossary_fixture(window)
    window.close()


def test_main_window_constructs(qtbot):
    window = MainWindow()
    qtbot.addWidget(window)

    from gui.components.translation_document_list import TranslationDocumentList
    assert isinstance(window.workspace_page.translation_document_list, TranslationDocumentList)
    for removed_alias in (
        "btn_start", "preview_table", "translation_document_selector", "preview_filter_buttons"
    ):
        assert not hasattr(window, removed_alias)
    assert not hasattr(window.workspace_page, "translation_task_panel")
    assert not hasattr(window, "file_edit")
    assert isinstance(window.workspace_page.btn_import_subtitles, QPushButton)
    assert isinstance(window.workspace_page.btn_start, QPushButton)
    assert isinstance(window.workspace_page.btn_stop, QPushButton)

    assert not hasattr(window, "batch_file_list")
    assert window.workspace_page.translation_scope_combo.currentData() == "current"
    assert hasattr(window, "chk_pack_export")
    assert window.batch_thread_spin.minimum() == 1
    assert window.batch_thread_spin.maximum() == 16
    assert 1 <= window.batch_thread_spin.value() <= 16
    assert isinstance(window.whisper_transcribe_page, WhisperTranscribePage)
    assert window.stackedWidget.indexOf(window.whisper_transcribe_page) >= 0


    assert isinstance(window.online_video_page, QWidget)
    assert window.stackedWidget.indexOf(window.online_video_page) >= 0
    assert not hasattr(window, "video_form_page")
    assert isinstance(window.bili_upload_page, QWidget)
    assert window.stackedWidget.indexOf(window.bili_upload_page) >= 0
    assert window.bili_upload_page.objectName() == "videoSubmissionInterface"
    assert sum(
        window.stackedWidget.widget(index).objectName() == "videoSubmissionInterface"
        for index in range(window.stackedWidget.count())
    ) == 1
    assert not hasattr(window, "btn_whisper_transcribe")

    assert isinstance(window.workspace_page.preview_table, SubtitlePreviewTable)
    assert isinstance(window.workspace_page.preview_model, SubtitleTableModel)
    assert window.workspace_page.preview_model.columnCount() == 4
    assert [
        window.workspace_page.preview_model.headerData(col, Qt.Horizontal, Qt.DisplayRole)
        for col in range(4)
    ] == ["开始时间", "结束时间", "原文", "译文"]
    # 行号改由垂直表头承载（取代旧的 "#" 列）
    assert not window.workspace_page.preview_table.verticalHeader().isHidden()
    assert window.workspace_page.preview_model.headerData(0, Qt.Vertical, Qt.DisplayRole) == "1"

    assert isinstance(window.workspace_page.progress_bar, QProgressBar)

    assert isinstance(window.source_lang_combo, EditableComboBox)
    assert isinstance(window.target_lang_combo, EditableComboBox)
    assert isinstance(window.batch_mode_combo, ComboBox)
    # API 字段不再关在模态对话框里，直接内联在设置页的「模型与接口」分栏。
    assert not hasattr(window, "btn_api_settings")
    assert window.settings_page.isAncestorOf(window.api_settings_form)
    assert window.settings_page.isAncestorOf(window.chk_remove_terminal_period)
    assert window.whisper_transcribe_page._subpages["quality"].isAncestorOf(
        window.whisper_transcribe_page.remove_trailing_period_check
    )
    assert window.whisper_transcribe_page._subpages["quality"].isAncestorOf(
        window.whisper_transcribe_page.punctuation_filter_check
    )
    assert not hasattr(window, "chk_remove_whisper_terminal_period")
    # 「翻译设置」「输出设置」两页已合并进单一的「设置」页。
    assert not hasattr(window, "translation_strategy_page")
    assert not hasattr(window, "output_settings_page")
    assert window.stackedWidget.indexOf(window.settings_page) >= 0
    # 「术语管理」也是：它配置的是提示词与词典，不是一块工作区。
    assert not hasattr(window, "terms_page")
    assert window.settings_page.isAncestorOf(window.btn_import_glossary)
    assert window.settings_page.isAncestorOf(window.chk_use_glossary)
    assert window.settings_page.isAncestorOf(window.radio_pre_prompt_post)
    assert window.settings_page.isAncestorOf(window.btn_check_subtitles)
    assert window.settings_page.isAncestorOf(window.chk_use_proper_nouns)

    assert isinstance(window.theme_toggle_button, QPushButton)
    assert window.theme_toggle_button.text() in {"开灯", "关灯"}
    assert window.theme_toggle_button.width() >= 56
    assert "themeToggle" not in window.navigationInterface.items


@pytest.mark.serial
@pytest.mark.real_components_page
def test_main_window_assembles_real_components_settings_page(qtbot, monkeypatch):
    monkeypatch.setattr(
        ComponentsSettingsPage,
        "refresh_resolution",
        lambda *_args, **_kwargs: None,
    )
    window = MainWindow()
    qtbot.addWidget(window)

    components_page = window.settings_page.components_page
    assert isinstance(components_page, ComponentsSettingsPage)
    assert window.settings_page.isAncestorOf(components_page)


def _geometry_inside_available_area(screen=None) -> QRect:
    """取一块保证整个落在可用区里的窗口矩形。

    保存和还原都会把屏外／超屏的几何夹回可用区，写死的坐标在可用区比它小的机器上
    就会被夹一下；而这两条用例验的是「放得下的几何原样往返」，参照系必须跟着实际
    的可用区走。
    """
    if screen is None:
        screen = QGuiApplication.primaryScreen()
    available = screen.availableGeometry()
    width = min(1300, available.width() - 80)
    height = min(950, available.height() - 80)
    return QRect(available.left() + 40, available.top() + 40, width, height)


def test_window_state_saved_on_close(isolated_main_window):
    window = isolated_main_window
    settings = QSettings("SubForgeTest", "MainWindowTest")
    settings.clear()

    target = _geometry_inside_available_area(window.screen())
    window.resize(target.size())
    window.move(target.topLeft())
    geometry = window.normalGeometry()
    # 落盘的是 frame 左上角，不是 normalGeometry() 的客户区左上角——恢复侧的
    # move() 吃的就是 frame 坐标（见 MainWindow._frame_offset）。这个替身没
    # show 过，偏移实际为 (0, 0)，但断言要按真实语义写，别把重合当等价。
    expected_pos = geometry.topLeft() - window._frame_offset()
    window.close()

    settings.sync()
    assert settings.value("pos") == expected_pos
    assert settings.value("size") == geometry.size()
    assert settings.value("maximized") in (False, "false", "False", 0, "0")
    settings.clear()


def test_window_state_restored_on_init(qtbot, monkeypatch, tmp_path):
    _isolate_ui_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "MainWindowTest")
    target = _geometry_inside_available_area()
    target.setSize(target.size().expandedTo(main_window_module._MIN_WINDOW_SIZE))
    settings = QSettings("SubForgeTest", "MainWindowTest")
    settings.clear()
    settings.setValue("pos", target.topLeft())
    settings.setValue("size", target.size())
    settings.setValue("maximized", False)

    window = MainWindow()
    qtbot.addWidget(window)

    assert window.pos() == target.topLeft()
    assert window.size() == target.size()
    settings.clear()


def test_batch_thread_count_roundtrips(isolated_main_window):
    window = isolated_main_window
    window.batch_thread_spin.setValue(5)
    window._save_ui_settings()
    data = UserSettingsStore().load()
    assert data["batch_thread_count"] == 5


def test_batch_pack_export_setting_defaults_on_and_roundtrips(isolated_main_window):
    window = isolated_main_window

    assert default_ui_settings()["batch_pack_export"] is True
    assert window.chk_pack_export.isChecked() is True

    window.chk_pack_export.setChecked(True)
    window._save_ui_settings()
    data = UserSettingsStore().load()
    assert data["batch_pack_export"] is True

    window.chk_pack_export.setChecked(False)
    window._load_ui_settings()
    assert window.chk_pack_export.isChecked() is True


def test_terminal_period_settings_roundtrip_independently(isolated_main_window):
    window = isolated_main_window
    window.chk_remove_terminal_period.setChecked(False)
    window.whisper_transcribe_page.remove_trailing_period_check.setChecked(False)
    window.whisper_transcribe_page.punctuation_filter_check.setChecked(False)

    window._save_ui_settings()
    data = UserSettingsStore().load()

    assert data["remove_terminal_period"] is False
    assert data["whisper_transcribe"]["srt_postprocess"]["remove_trailing_period"] is False
    assert data["whisper_transcribe"]["srt_postprocess"]["remove_punctuation_only_cues"] is False

    window.chk_remove_terminal_period.setChecked(True)
    window.whisper_transcribe_page.remove_trailing_period_check.setChecked(True)
    window.whisper_transcribe_page.punctuation_filter_check.setChecked(True)
    window._load_ui_settings()

    assert window.chk_remove_terminal_period.isChecked() is False
    assert window.whisper_transcribe_page.remove_trailing_period_check.isChecked() is False
    assert window.whisper_transcribe_page.punctuation_filter_check.isChecked() is False
    assert window.whisper_transcribe_page.serialize_settings()["srt_postprocess"][
        "remove_trailing_period"
    ] is False
    assert window.whisper_transcribe_page.serialize_settings()["srt_postprocess"][
        "remove_punctuation_only_cues"
    ] is False


def test_missing_ui_settings_uses_hardcoded_defaults(isolated_main_window):
    window = isolated_main_window

    assert window.source_lang_combo.currentText() == "English"
    assert window.target_lang_combo.currentText() == "Simplified Chinese"
    assert window.batch_limit_spin.value() == 25
    assert window.chk_force_json.isChecked() is True
    assert window.chk_auto_retry.isChecked() is True
    assert window.chk_pack_export.isChecked() is True
    assert window.chk_remove_terminal_period.isChecked() is True
    assert window.whisper_transcribe_page.remove_trailing_period_check.isChecked() is DEFAULT_SRT_POSTPROCESS["remove_trailing_period"]
    assert window.whisper_transcribe_page.punctuation_filter_check.isChecked() is True
    assert window.target_chars_spin.value() == 18

    whisper = window.whisper_transcribe_page.serialize_settings()
    assert whisper["backend"] == "auto"
    assert whisper["max_parallel_jobs"] == 2
    assert whisper["vad"]["threshold"] == DEFAULT_VAD["threshold"]
    assert whisper["srt_postprocess"]["remove_trailing_period"] is DEFAULT_SRT_POSTPROCESS["remove_trailing_period"]
    assert whisper["srt_postprocess"]["remove_punctuation_only_cues"] is True
    assert whisper["whisper_cli"]["prompt"] == default_ui_settings()["whisper_transcribe"]["whisper_cli"]["prompt"]


def test_source_language_includes_auto_but_target_language_does_not(isolated_main_window):
    window = isolated_main_window
    source = window.source_lang_combo
    target = window.target_lang_combo

    auto_index = source.findText("Auto")
    assert auto_index >= 0
    source.setCurrentIndex(auto_index)
    assert source.currentText() == "Auto"
    assert window._build_translate_config().source_lang == "Auto"
    assert target.findText("Auto") == -1

    window._save_ui_settings()
    source.setCurrentText("English")
    window._load_ui_settings()
    assert source.currentText() == "Auto"
    assert source.currentIndex() == auto_index


@pytest.mark.parametrize(
    ("source_language", "target_language"),
    [
        ("Auto", "Simplified Chinese"),
        ("Esperanto", "Mongolian"),
    ],
)
def test_language_settings_roundtrip_accepts_custom_values(
    isolated_main_window, qtbot, source_language, target_language
):
    window = isolated_main_window
    source = window.source_lang_combo
    target = window.target_lang_combo

    source.selectAll()
    qtbot.keyClicks(source, source_language)
    target.selectAll()
    qtbot.keyClicks(target, target_language)
    assert source.currentText() == source_language
    assert target.currentText() == target_language

    window._save_ui_settings()
    data = UserSettingsStore().load()
    assert data["source_lang"] == source_language
    assert data["target_lang"] == target_language

    source.setCurrentText("English")
    target.setCurrentText("Simplified Chinese")
    window._load_ui_settings()

    assert source.currentText() == source_language
    assert target.currentText() == target_language


def test_missing_ui_settings_uses_default_theme():
    import main as app_main

    assert app_main._load_theme_pref() is Theme.LIGHT


@pytest.mark.parametrize(
    "stored, expected",
    [
        ("light", Theme.LIGHT),
        ("dark", Theme.DARK),
        ("auto", Theme.AUTO),
        ("AUTO", Theme.AUTO),
        ("unknown", Theme.LIGHT),
    ],
)
def test_load_theme_pref_preserves_every_supported_value(monkeypatch, stored, expected):
    import main as app_main

    monkeypatch.setattr(app_main, "load_user_settings", lambda: {"theme": stored})

    result = app_main._load_theme_pref()

    assert result is expected
    assert result in (Theme.LIGHT, Theme.DARK, Theme.AUTO), (
        "正向对照：加载器必须返回真实 Theme 枚举，而不是原始字符串"
    )


def test_theme_selector_exposes_every_supported_value(qtbot):
    window = MainWindow()
    qtbot.addWidget(window)

    values = {
        window.theme_combo.itemData(index)
        for index in range(window.theme_combo.count())
    }

    assert values == {"light", "dark", "auto"}


@pytest.mark.serial
def test_theme_selector_applies_and_preserves_auto_preference(
    isolated_main_window, monkeypatch
):
    window = isolated_main_window
    applied = []
    previous_theme = qconfig.themeMode.value
    real_set_theme = main_window_module.set_fluent_theme

    def record_and_apply(theme):
        applied.append(theme)
        real_set_theme(theme)

    monkeypatch.setattr(main_window_module, "set_fluent_theme", record_and_apply)
    try:
        window.theme_combo.setCurrentIndex(window.theme_combo.findData("auto"))
        monkeypatch.setattr(main_window_module, "isDarkTheme", lambda: True)

        assert applied == [Theme.AUTO]
        assert window._current_theme_value() == "auto"
        window._sync_theme_combo()
        assert window.theme_combo.currentData() == "auto"

        window._save_ui_settings()
        assert UserSettingsStore().load()["theme"] == "auto"
    finally:
        apply_fluent_theme(QApplication.instance(), previous_theme)


@pytest.mark.parametrize("binding", ["PySide6", "PySide2", "PyQt6"])
def test_every_foreign_qt_binding_is_rejected_before_main_window_build(binding):
    import main as app_main

    with pytest.raises(SystemExit) as excinfo:
        app_main._require_pyqt5_fluent_widgets({binding: object()})

    message = str(excinfo.value)
    assert binding in message
    assert "PyQt5" in message
    assert app_main._require_pyqt5_fluent_widgets({"PyQt5": object()}) is None


def test_missing_pyqt5_is_reported_as_an_environment_error(monkeypatch):
    """缺 PyQt5 时也必须在 GUI 模块导入前给出 venv 指路信息。"""
    import builtins
    import runpy

    real_import = builtins.__import__

    def block_pyqt5(name, *args, **kwargs):
        if name.startswith("PyQt5"):
            raise ModuleNotFoundError("No module named 'PyQt5'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_pyqt5)

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "main.py"))

    message = str(excinfo.value)
    assert "需要 PyQt5 版" in message
    assert "项目 venv" in message
    assert "main_window" not in message, "拦截发生得太晚，已经进入 GUI 导入链"


def test_python_version_floor_matches_the_datetime_utc_requirement():
    """下限必须是 3.11：subforge_app/components 用了 3.11 才有的 datetime.UTC。"""
    import main as app_main

    assert app_main._MIN_PYTHON == (3, 11)


@pytest.mark.parametrize("version", [(3, 8), (3, 9), (3, 10), (2, 7)])
def test_require_python_version_rejects_interpreters_below_the_floor(version):
    import main as app_main

    with pytest.raises(SystemExit) as excinfo:
        app_main._require_python_version(version)

    message = str(excinfo.value)
    # 必须点名版本，而不是把 datetime 的 ImportError 原样抛给用户。
    assert "Python 3.11" in message
    assert f"Python {version[0]}.{version[1]}" in message
    assert "py -3.11 -m venv .venv" in message


@pytest.mark.parametrize("version", [(3, 11), (3, 12), (3, 13), (4, 0)])
def test_require_python_version_accepts_the_floor_and_above(version):
    import main as app_main

    assert app_main._require_python_version(version) is None


def test_require_python_version_defaults_to_the_running_interpreter():
    """无参调用读 sys.version_info；当前 venv 已满足下限，因此不得抛出。"""
    import main as app_main

    assert sys.version_info[:2] >= app_main._MIN_PYTHON
    assert app_main._require_python_version() is None


@pytest.mark.serial
def test_batch_translate_worker_respects_max_workers(monkeypatch):
    active = 0
    peak = 0
    lock = threading.Lock()

    worker = BatchTranslateWorker(
        ["one.srt", "two.srt", "three.srt", "four.srt"], APIConfig(), TranslateConfig(),
        max_workers=2,
    )

    def translate(path, *args, **kwargs):
        nonlocal active, peak
        with worker._request_limiter.slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.04)
            with lock:
                active -= 1
            return {"path": path, "subtitles": [], "translations": {}, "error": None}

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    worker.run()
    assert peak == 2


@pytest.mark.serial
def test_fatal_file_does_not_stop_concurrent_file(monkeypatch, qtbot):
    b_started = threading.Event()
    release_b = threading.Event()
    a_consumed = threading.Event()

    class ActiveTranslator:
        def __init__(self):
            self.stop_count = 0

        def stop(self):
            self.stop_count += 1

    active_b = ActiveTranslator()
    worker = BatchTranslateWorker(
        ["a.srt", "b.srt"], APIConfig(), TranslateConfig(), max_workers=2,
    )

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        if Path(path).name == "a.srt":
            assert b_started.wait(1), "b.srt did not start concurrently"
            return {
                "path": path,
                "subtitles": [],
                "translations": {},
                "error": "server unavailable",
                "fatal": True,
                "status": "error",
                "missing_ids": [],
            }

        worker._register_translator(path, active_b)
        b_started.set()
        try:
            assert release_b.wait(2), "test did not release b.srt"
        finally:
            worker._unregister_translator(path, active_b)
        return {
            "path": path,
            "subtitles": [],
            "translations": {1: "translated"},
            "error": None,
            "status": "success",
            "missing_ids": [],
        }

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    worker.file_done_signal.connect(
        lambda path, *_args: (
            a_consumed.set() if Path(path).name == "a.srt" else None
        )
    )
    with qtbot.waitSignal(worker.finished_signal, timeout=2000) as blocker:
        worker.start()
        try:
            qtbot.waitUntil(a_consumed.is_set, timeout=2000)
            assert active_b.stop_count == 0
            release_b.set()
        finally:
            release_b.set()
            worker.wait(2000)

    results, stopped = blocker.args
    assert stopped is False
    b_result = next(result for path, result in results.items() if Path(path).name == "b.srt")
    assert b_result["status"] == "success"


@pytest.mark.serial
def test_queued_files_continue_after_fatal_file(monkeypatch, qtbot):
    started = []
    worker = BatchTranslateWorker(
        ["a.srt", "b.srt", "c.srt"],
        APIConfig(),
        TranslateConfig(),
        max_workers=1,
    )

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        name = Path(path).name
        started.append(name)
        if name == "a.srt":
            return {
                "path": path,
                "subtitles": [],
                "translations": {},
                "error": "invalid response",
                "fatal": True,
                "status": "error",
                "missing_ids": [],
            }
        return {
            "path": path,
            "subtitles": [],
            "translations": {1: name},
            "error": None,
            "status": "success",
            "missing_ids": [],
        }

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    with qtbot.waitSignal(worker.finished_signal, timeout=2000) as blocker:
        worker.start()
    worker.wait(2000)

    results, stopped = blocker.args
    statuses = {Path(path).name: result["status"] for path, result in results.items()}
    assert sorted(started) == ["a.srt", "b.srt", "c.srt"]
    assert statuses == {"a.srt": "error", "b.srt": "success", "c.srt": "success"}
    assert stopped is False


@pytest.mark.serial
def test_user_stop_cancels_all_admitted_files(monkeypatch, qtbot):
    all_started = threading.Event()
    started = []
    translators = {}
    worker = BatchTranslateWorker(
        ["a.srt", "b.srt", "c.srt"],
        APIConfig(),
        TranslateConfig(),
        max_workers=2,
    )

    class ActiveTranslator:
        def __init__(self):
            self.stopped = threading.Event()
            self.stop_count = 0

        def stop(self):
            self.stop_count += 1
            self.stopped.set()

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        name = Path(path).name
        started.append(name)
        translator = ActiveTranslator()
        translators[name] = translator
        worker._register_translator(path, translator)
        if len(translators) == 3:
            all_started.set()
        try:
            assert translator.stopped.wait(2), f"{name} did not receive stop"
        finally:
            worker._unregister_translator(path, translator)
        return {
            "path": path,
            "subtitles": [],
            "translations": {},
            "error": None,
            "stopped": True,
            "status": "stopped",
            "missing_ids": [],
        }

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    worker.start()
    assert all_started.wait(1), "active files did not start"
    with qtbot.waitSignal(worker.finished_signal, timeout=2000) as blocker:
        worker.stop()
        worker.stop()
    worker.wait(2000)

    results, stopped = blocker.args
    assert sorted(started) == ["a.srt", "b.srt", "c.srt"]
    assert {Path(path).name for path in results} == {"a.srt", "b.srt", "c.srt"}
    assert all(translator.stop_count == 1 for translator in translators.values())
    assert stopped is True


@pytest.mark.serial
def test_cancelled_future_emits_one_stopped_file_result(monkeypatch, qtbot):
    from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor

    active_started = threading.Event()
    release_active = threading.Event()
    monkeypatch.setattr(
        "gui.worker._FileExecutor",
        lambda: RealThreadPoolExecutor(max_workers=1),
    )
    worker = BatchTranslateWorker(
        ["active.srt", "queued.srt"], APIConfig(), TranslateConfig(), max_workers=2,
    )
    file_done = []

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        active_started.set()
        assert release_active.wait(2), "test did not release active file"
        return {
            "path": path,
            "subtitles": [],
            "translations": {},
            "error": None,
            "stopped": True,
            "status": "stopped",
            "missing_ids": [],
        }

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    worker.file_done_signal.connect(
        lambda path, translations, error, result: file_done.append(
            (path, translations, error, result)
        )
    )

    worker.start()
    assert active_started.wait(1), "active file did not start"
    qtbot.waitUntil(lambda: len(worker._futures) == 2, timeout=1000)
    try:
        with qtbot.waitSignal(worker.finished_signal, timeout=2000) as blocker:
            worker.stop()
            release_active.set()
    finally:
        release_active.set()
        worker.wait(2000)

    results, stopped = blocker.args
    assert stopped is True
    queued_done = [item for item in file_done if Path(item[0]).name == "queued.srt"]
    assert len(queued_done) == 1
    path, translations, error, result = queued_done[0]
    assert Path(path).name == "queued.srt"
    assert translations == {}
    assert error == ""
    assert result["status"] == "stopped"
    assert result["stopped"] is True
    assert results[path] == result
    assert worker.file_results[path] == result


@pytest.mark.serial
def test_scheduler_failure_still_finishes_each_submitted_file(monkeypatch, qtbot):
    worker = BatchTranslateWorker(
        ["a.srt", "b.srt"], APIConfig(), TranslateConfig(), max_workers=2,
    )
    file_done = []

    monkeypatch.setattr(
        worker,
        "_translate_one_file",
        lambda task_input, *args, **kwargs: {
            "path": task_input.path,
            "subtitles": [],
            "translations": {1: Path(task_input.path).name},
            "error": None,
            "status": "success",
            "missing_ids": [],
        },
    )
    monkeypatch.setattr(
        "gui.worker.wait",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("scheduler failed")),
    )
    worker.file_done_signal.connect(
        lambda path, translations, error, result: file_done.append((path, result))
    )

    with qtbot.waitSignal(worker.error_signal, timeout=2000) as blocker:
        worker.start()
    worker.wait(2000)

    assert blocker.args == ["scheduler failed"]
    assert sorted(Path(path).name for path, _result in file_done) == ["a.srt", "b.srt"]
    assert all(result["status"] == "success" for _path, result in file_done)
    assert len(worker.file_results) == 2


@pytest.mark.serial
def test_scheduler_failure_stops_active_file_without_user_cancel(monkeypatch, qtbot):
    started = threading.Event()

    class ActiveTranslator:
        def __init__(self):
            self.stopped = threading.Event()
            self.stop_count = 0

        def stop(self):
            self.stop_count += 1
            self.stopped.set()

    active = ActiveTranslator()
    worker = BatchTranslateWorker(
        ["active.srt"], APIConfig(), TranslateConfig(), max_workers=1,
    )

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        worker._register_translator(path, active)
        started.set()
        try:
            assert active.stopped.wait(2), "scheduler failure did not stop active file"
        finally:
            worker._unregister_translator(path, active)
        return {
            "path": path,
            "subtitles": [],
            "translations": {},
            "error": None,
            "stopped": True,
            "status": "stopped",
            "missing_ids": [],
        }

    def fail_scheduler(*args, **kwargs):
        assert started.wait(1), "active file did not start"
        raise RuntimeError("scheduler failed")

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    monkeypatch.setattr("gui.worker.wait", fail_scheduler)
    with qtbot.waitSignal(worker.error_signal, timeout=2000):
        worker.start()
    worker.wait(2000)

    result = next(iter(worker.file_results.values()))
    assert active.stop_count == 1
    assert result["status"] == "stopped"
    assert worker._cancel_requested is False


@pytest.mark.serial
def test_multiple_file_failures_are_recorded_independently(monkeypatch, qtbot):
    worker = BatchTranslateWorker(
        ["a.srt", "b.srt", "good.srt"],
        APIConfig(),
        TranslateConfig(),
        max_workers=3,
    )
    file_done = []

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        name = Path(path).name
        if name != "good.srt":
            return {
                "path": path,
                "subtitles": [],
                "translations": {},
                "error": f"{name} failed",
                "fatal": True,
                "status": "error",
                "missing_ids": [],
            }
        return {
            "path": path,
            "subtitles": [],
            "translations": {1: "translated"},
            "error": None,
            "status": "success",
            "missing_ids": [],
        }

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    worker.file_done_signal.connect(
        lambda path, translations, error, result: file_done.append(path)
    )
    with qtbot.waitSignal(worker.finished_signal, timeout=2000) as blocker:
        worker.start()
    worker.wait(2000)

    results, stopped = blocker.args
    statuses = {Path(path).name: result["status"] for path, result in results.items()}
    assert stopped is False
    assert statuses == {"a.srt": "error", "b.srt": "error", "good.srt": "success"}
    assert sorted(Path(path).name for path in worker.failed_paths) == ["a.srt", "b.srt"]
    assert sorted(Path(path).name for path in file_done) == ["a.srt", "b.srt", "good.srt"]


@pytest.mark.serial
def test_batch_translate_worker_one_worker_is_serial(monkeypatch):
    active = 0
    peak = 0
    lock = threading.Lock()
    worker = BatchTranslateWorker(["one.srt", "two.srt"], APIConfig(), TranslateConfig(), max_workers=1)

    def translate(path, *args, **kwargs):
        nonlocal active, peak
        with worker._request_limiter.slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return {"path": path, "subtitles": [], "translations": {}, "error": None}

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    worker.run()
    assert peak == 1


@pytest.mark.serial
def test_batch_translate_worker_accepts_dynamic_paths(monkeypatch):
    one_started = threading.Event()
    two_started = threading.Event()
    release_one = threading.Event()
    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(),
        max_workers=2, accept_dynamic_inputs=True,
    )

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        name = Path(path).name
        if name == "one.srt":
            one_started.set()
            release_one.wait(timeout=1)
        elif name == "two.srt":
            two_started.set()
        return {"path": path, "subtitles": [], "translations": {}, "error": None}

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    runner = threading.Thread(target=worker.run)
    runner.start()
    assert one_started.wait(timeout=1), "one.srt did not start"

    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 1
    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0
    assert two_started.wait(timeout=1), "two.srt did not start"
    assert not release_one.is_set(), (
        "one.srt must still be running when two.srt starts"
    )

    release_one.set()
    worker.close_dynamic_inputs()
    runner.join(timeout=2)
    assert not runner.is_alive()
    assert one_started.is_set()
    assert two_started.is_set()


@pytest.mark.serial
def test_ordinary_batch_accepts_live_import_while_work_is_active(monkeypatch):
    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(),
        max_workers=2, accept_live_inputs=True,
    )

    def translate(task_input, *args, **kwargs):
        path = task_input.path
        if Path(path).name == "one.srt":
            first_started.set()
            assert release_first.wait(2)
        else:
            second_started.set()
        return {"path": path, "subtitles": [], "translations": {}, "error": None}

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    runner = threading.Thread(target=worker.run)
    runner.start()
    try:
        assert first_started.wait(1)
        assert worker.add_inputs([TranslationInput(path="two.srt")]) == 1
        assert second_started.wait(1)
        release_first.set()
        runner.join(timeout=2)
        assert not runner.is_alive()
    finally:
        release_first.set()
        runner.join(timeout=2)


def test_running_batch_prioritizes_a_pending_file_without_exceeding_worker_limit():
    worker = BatchTranslateWorker(
        ["one.srt", "two.srt"],
        APIConfig(),
        TranslateConfig(),
        max_workers=2,
        accept_live_inputs=True,
    )
    occupied = object()
    with worker._queue_condition:
        worker._is_running = True
        worker._accepting_live_inputs = True
        worker._futures.add(occupied)

    assert worker.can_prioritize_input("two.srt") is True
    replacement = TranslationInput(path="two.srt", selected_ids=(1,))
    assert worker.prioritize_input(replacement) is True
    assert Path(worker._pending_paths[0]).name == "two.srt"
    assert worker.task_inputs[normalize_path("two.srt")].selected_ids == (1,)

    with worker._queue_condition:
        worker._futures.add(object())
    assert worker.can_prioritize_input("one.srt") is True
    assert worker.prioritize_input(TranslationInput(path="one.srt")) is True
    assert len(worker._futures) == worker.max_workers
    assert Path(worker._pending_paths[0]).name == "one.srt"


@pytest.mark.serial
def test_batch_translate_worker_dynamic_inputs_are_serial_with_one_worker(monkeypatch):
    """A later watched SRT waits while A still occupies the only request slot."""
    a_started = threading.Event()
    b_started = threading.Event()
    release_a = threading.Event()
    worker = BatchTranslateWorker(
        ["a.srt"], APIConfig(), TranslateConfig(),
        max_workers=1, accept_dynamic_inputs=True,
    )

    def translate(task_input, *args, **kwargs):
        with worker._request_limiter.slot():
            path = task_input.path
            if Path(path).name == "a.srt":
                a_started.set()
                assert release_a.wait(2), "test cleanup did not release a.srt"
            else:
                b_started.set()
            return {"path": path, "subtitles": [], "translations": {}, "error": None}

    monkeypatch.setattr(worker, "_translate_one_file", translate)
    runner = threading.Thread(target=worker.run)
    runner.start()
    try:
        assert a_started.wait(1), "a.srt did not start"
        assert worker.add_inputs([TranslationInput(path="b.srt")]) == 1
        assert not b_started.wait(0.1), "b.srt started without an idle worker"
        release_a.set()
        assert b_started.wait(1), "b.srt did not start after a.srt completed"
        worker.close_dynamic_inputs()
        runner.join(timeout=2)
        assert not runner.is_alive()
    finally:
        release_a.set()
        worker.close_dynamic_inputs()
        runner.join(timeout=2)


@pytest.mark.serial
def test_dynamic_worker_waiting_for_watched_input_exits_after_producer_close(monkeypatch):
    worker = BatchTranslateWorker(
        [], APIConfig(), TranslateConfig(), accept_dynamic_inputs=True,
    )
    waiting = threading.Event()

    def record_pipeline_log(message, *args, **kwargs):
        if "waiting for next watched-folder SRT" in str(message):
            waiting.set()

    monkeypatch.setattr("gui.worker.logger.info", record_pipeline_log)
    runner = threading.Thread(target=worker.run)
    runner.start()
    try:
        assert waiting.wait(1), "worker did not enter the dynamic input wait state"
        worker.close_dynamic_inputs()
        runner.join(timeout=2)
        assert not runner.is_alive()
    finally:
        worker.close_dynamic_inputs()
        runner.join(timeout=2)


def test_batch_translate_worker_rejects_dynamic_paths_when_not_enabled():
    worker = BatchTranslateWorker(["one.srt"], APIConfig(), TranslateConfig())

    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0
    assert [Path(path).name for path in worker.srt_paths] == ["one.srt"]
    assert "two.srt" not in worker._known_paths
    assert not worker._pending_paths or all(Path(path).name == "one.srt" for path in worker._pending_paths)


def test_batch_translate_worker_rejects_paths_after_dynamic_inputs_close():
    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(), accept_dynamic_inputs=True,
    )

    worker.close_dynamic_inputs()
    worker.close_dynamic_inputs()

    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0
    assert [Path(path).name for path in worker.srt_paths] == ["one.srt"]
    assert "two.srt" not in worker._known_paths
    assert not worker._pending_paths or all(Path(path).name == "one.srt" for path in worker._pending_paths)


def test_batch_translate_worker_rejects_paths_after_stop():
    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(), accept_dynamic_inputs=True,
    )

    worker.stop()

    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0
    assert [Path(path).name for path in worker.srt_paths] == ["one.srt"]
    assert "two.srt" not in worker._known_paths
    assert not worker._pending_paths or all(Path(path).name == "one.srt" for path in worker._pending_paths)


def test_batch_translate_worker_rejects_paths_after_run(monkeypatch):
    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(), accept_dynamic_inputs=True,
    )
    monkeypatch.setattr(
        worker,
        "_translate_one_file",
        lambda path, *args, **kwargs: {"path": path, "subtitles": [], "translations": {}, "error": None},
    )

    worker.close_dynamic_inputs()
    worker.run()

    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0
    assert [Path(path).name for path in worker.srt_paths] == ["one.srt"]
    assert "two.srt" not in worker._known_paths
    assert not worker._pending_paths


def test_batch_translate_worker_dynamic_input_lifecycle():
    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(), accept_dynamic_inputs=True,
    )

    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0
    assert [Path(p).name for p in worker.srt_paths] == ["one.srt"]

    worker.close_dynamic_inputs()
    assert worker.add_inputs([TranslationInput(path="three.srt")]) == 0

    worker = BatchTranslateWorker(
        ["one.srt"], APIConfig(), TranslateConfig(), accept_dynamic_inputs=True,
    )
    worker.stop()
    assert worker.add_inputs([TranslationInput(path="two.srt")]) == 0


def test_background_batch_updates_do_not_take_active_preview(translation_workspace, tmp_path):
    first = tmp_path / "first.srt"
    second = tmp_path / "second.srt"
    first.write_text(_MINIMAL_SRT, encoding="utf-8")
    second.write_text(_MINIMAL_SRT, encoding="utf-8")
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(first), str(second)])
    window.translation_controller._switch_to_batch_file(str(first))

    window.translation_controller._on_batch((str(second), {1: "second translation"}))

    assert window.translation_controller._document_manager.active_path == str(first)
    assert window.translation_controller._document is window.translation_controller._document_manager.get(str(first))
    assert window.translation_controller._document_manager.get(str(second)).translations[1] == "second translation"


def test_completed_file_ignores_late_progress_and_preview_failure_cannot_block_export(
    translation_workspace, monkeypatch, tmp_path
):
    srt_path = tmp_path / "completed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    window.translation_controller._switch_to_batch_file(str(srt_path))
    window.chk_auto_export.setChecked(True)
    submitted = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export",
        lambda tasks, automatic: submitted.extend(tasks),
    )
    monkeypatch.setattr(window.translation_controller, "_populate_preview", lambda: (_ for _ in ()).throw(RuntimeError("render failed"))
    )

    window.translation_controller._on_batch_file_done(
        str(srt_path), {1: "第一句", 2: "第二句"}
    )

    assert str(srt_path) in window.translation_controller._batch_completed_paths
    assert len(submitted) == 1
    assert window.workspace_page.progress_bar.value() == 100

    # 终态之后的迟到进度事件必须被丢弃，而不是把这个文件推回 95%。
    window.translation_controller._on_translation_progress(
        TranslationProgress(
            run_id=window.translation_controller._progress.run_id or "",
            path=str(srt_path),
            sequence=999,
            batch_index=41,
            total_batches=43,
            target_count=2,
            settled_count=1,
            succeeded_count=1,
        )
    )

    assert window.workspace_page.progress_bar.value() == 100
    assert "95%" not in window.workspace_page.progress_label.text()


def test_stopped_dynamic_translation_is_not_completed_or_auto_exported(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    srt_path = tmp_path / "stopped.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    path = str(srt_path.resolve())
    window.translation_controller._add_batch_file_paths([path])
    window.translation_controller._switch_to_batch_file(path)
    window.chk_auto_export.setChecked(True)
    exported = []
    monkeypatch.setattr(window.translation_controller, "_submit_auto_export", lambda *args: exported.append(args)
    )

    window.translation_controller._on_batch_file_done(
        path,
        {1: "已完成的一条"},
        "",
        {"status": "stopped", "stopped": True, "missing_ids": [2]},
    )

    assert path not in window.translation_controller._batch_completed_paths
    assert exported == []
    assert "已停止" in window.workspace_page.progress_label.text()
    assert window.translation_controller._document_manager.get_error(path)


def test_failed_batch_file_is_not_completed_or_auto_exported(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    srt_path = tmp_path / "failed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    path = str(srt_path.resolve())
    window.translation_controller._add_batch_file_paths([path])
    window.translation_controller._switch_to_batch_file(path)
    window.chk_auto_export.setChecked(True)
    exported = []
    monkeypatch.setattr(window.translation_controller, "_submit_auto_export", lambda *args: exported.append(args)
    )

    window.translation_controller._on_batch_file_done(
        path,
        {1: "partial translation"},
        "invalid response",
        {"status": "error", "missing_ids": []},
    )

    assert path not in window.translation_controller._batch_completed_paths
    assert exported == []
    assert "翻译失败" in window.workspace_page.progress_label.text()
    assert "已完成" not in window.workspace_page.progress_label.text()
    assert window.translation_controller._document_manager.get_error(path) == "invalid response"


def test_batch_summary_separates_partial_failure_statuses(
    translation_workspace, monkeypatch
):
    class FinishedWorker:
        srt_paths = ["success.srt", "incomplete.srt", "error.srt"]

        def isRunning(self):
            return False

    window = translation_workspace
    worker = FinishedWorker()
    window.translation_controller._batch_worker = worker
    monkeypatch.setattr(main_window_module.InfoBar, "warning", lambda **kwargs: None)
    results = {
        "success.srt": {"status": "success"},
        "incomplete.srt": {"status": "incomplete", "missing_ids": [1]},
        "error.srt": {"status": "error", "error": "invalid response"},
    }

    try:
        window.translation_controller._on_batch_all_done(worker, results, stopped=False)
        summary = window.workspace_page.progress_label.text()
        assert "批量处理结束（含失败）" in summary
        assert "成功 1 个" in summary
        assert "未完成 1 个" in summary
        assert "失败 1 个" in summary
        assert "已取消 0 个" in summary
        assert "已停止" not in summary
    finally:
        window.translation_controller._batch_worker = None


def test_cancelled_batch_summary_preserves_progress_and_counts_queued_files(
    translation_workspace
):
    class FinishedWorker:
        srt_paths = ["success.srt", "active.srt", "queued.srt"]

        def isRunning(self):
            return False

    window = translation_workspace
    worker = FinishedWorker()
    window.translation_controller._batch_worker = worker
    window.translation_controller._progress.begin_run(
        "run-a",
        {path: 10 for path in worker.srt_paths},
        succeeded_baselines={"success.srt": 10, "active.srt": 1},
    )
    window.workspace_page.progress_bar.setValue(36)
    results = {
        "success.srt": {"status": "success"},
        "active.srt": {"status": "stopped", "stopped": True},
    }

    try:
        window.translation_controller._on_batch_all_done(worker, results, stopped=True)
        summary = window.workspace_page.progress_label.text()
        assert window.workspace_page.progress_bar.value() == 36
        assert "批量翻译已停止" in summary
        assert "成功 1 个" in summary
        assert "已取消 2 个" in summary
        assert window.translation_controller._batch_translation_finished is False
        assert window.translation_controller._progress.active is False
    finally:
        window.translation_controller._batch_worker = None


def test_late_auto_export_does_not_overwrite_cancelled_batch_summary(
    translation_workspace, tmp_path
):
    class FinishedWorker:
        def __init__(self, path):
            self.srt_paths = [path]

        def isRunning(self):
            return False

    window = translation_workspace
    srt_path = tmp_path / "cancelled.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    path = str(srt_path.resolve())
    window.translation_controller._add_batch_file_paths([path])
    window.translation_controller._switch_to_batch_file(path)
    worker = FinishedWorker(path)
    window.translation_controller._batch_worker = worker
    window.workspace_page.progress_bar.setValue(37)

    try:
        window.translation_controller._on_batch_all_done(
            worker,
            {path: {"status": "stopped", "stopped": True}},
            stopped=True,
        )
        cancelled_summary = window.workspace_page.progress_label.text()
        window.translation_controller._on_batch_export_file_done(
            path, str(tmp_path / "translated.srt"), {}, automatic=True
        )

        assert window.workspace_page.progress_bar.value() == 37
        assert window.workspace_page.progress_label.text() == cancelled_summary
    finally:
        window.translation_controller._batch_worker = None


def _register_stream_test_worker(window, worker):
    keys = window.translation_controller._document_manager.paths()
    snapshot = window.translation_controller._build_run_snapshot()
    task = window.translation_controller._translation_tasks.try_start("batch", keys, {key: window.translation_controller._document_manager.revision(key) for key in keys}, snapshot=snapshot)
    assert task is not None
    worker.snapshot = snapshot
    worker.progress_cache = {}
    worker.task_inputs = {key: window.translation_controller._task_input_for(key) for key in keys}
    worker.running = worker.isRunning()
    worker.isRunning = lambda: worker.running
    assert window.translation_controller._translation_tasks.attach_worker(task, worker)
    assert window.translation_controller._translation_tasks.mark_running(task)
    window.translation_controller._batch_worker = worker
    window.translation_controller._whisper_stream_worker = worker
    return task


def _record_subtitle_imports(window, monkeypatch, imported):
    original = window.translation_controller._import_subtitle_paths
    def record(paths, **kwargs):
        imported.append(list(paths))
        return original(paths, **kwargs)
    monkeypatch.setattr(window.translation_controller, "_import_subtitle_paths", record)


def test_manual_import_can_join_running_batch(translation_workspace, tmp_path):
    class StreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def __init__(self):
            self.added = []

        def isRunning(self):
            return True

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            self.added.extend(task_input.path for task_input in inputs)
            return len(inputs)

    window = translation_workspace
    worker = StreamWorker()
    _register_stream_test_worker(window, worker)
    srt_path = tmp_path / "manually-added.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    added = window.translation_controller._import_batch_file_paths([str(srt_path)])
    queued = window.translation_controller._queue_imported_paths_in_active_batch(added)

    assert queued == 1
    assert worker.added == [str(srt_path)]
    worker.running = False
    task = window.translation_controller._translation_tasks.task_for_worker(worker)
    if task is not None:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._translation_tasks.cleanup(task, worker)
    window.translation_controller._batch_worker = None
    window.translation_controller._whisper_stream_worker = None


@pytest.mark.parametrize(
    ("accept_input", "expected_task_count", "expected_percent"),
    [(True, 3, 66), (False, 2, 100)],
)
def test_live_import_refreshes_progress_only_when_accepted(
    translation_workspace, tmp_path, accept_input, expected_task_count, expected_percent
):
    class StreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def __init__(self):
            self.added = []

        def isRunning(self):
            return True

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            if not accept_input:
                return 0
            self.added.extend(task_input.path for task_input in inputs)
            return len(inputs)

    window = translation_workspace
    existing_paths = []
    for name in ("existing-a.srt", "existing-b.srt"):
        srt_path = tmp_path / name
        srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
        existing_paths.append(str(srt_path.resolve()))
    window.translation_controller._add_batch_file_paths(existing_paths)
    window.translation_controller._switch_to_batch_file(existing_paths[0])
    window.translation_controller._progress.begin_run("run-a", {path: 2 for path in existing_paths})
    for path in existing_paths:
        window.translation_controller._progress.settle(
            path, target_count=2, succeeded_count=2, failed_count=0
        )
    window.translation_controller._render_batch_progress(existing_paths[0])
    assert window.workspace_page.progress_bar.value() == 100
    assert "总体 4/4 条 (100%)" in window.workspace_page.progress_label.text()

    worker = StreamWorker()
    _register_stream_test_worker(window, worker)
    added_file = tmp_path / "added.srt"
    added_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    added_paths = window.translation_controller._import_batch_file_paths([str(added_file)])

    queued = window.translation_controller._queue_imported_paths_in_active_batch(added_paths)

    assert queued == int(accept_input)
    assert window.translation_controller._progress.view().task_count == expected_task_count
    assert window.workspace_page.progress_bar.value() == expected_percent
    if accept_input:
        assert worker.added == added_paths
        assert "总体 4/6 条 (66%)" in window.workspace_page.progress_label.text()
    else:
        assert worker.added == []
        assert "总体 4/4 条 (100%)" in window.workspace_page.progress_label.text()
    worker.running = False
    task = window.translation_controller._translation_tasks.task_for_worker(worker)
    if task is not None:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._translation_tasks.cleanup(task, worker)
    window.translation_controller._batch_worker = None
    window.translation_controller._whisper_stream_worker = None


def test_batch_export_worker_continues_after_single_file_error(monkeypatch, tmp_path):
    written = []
    failures = []
    subtitles = []
    tasks = [
        {"path": "bad.srt", "subtitles": subtitles, "translations": {}, "output_dir": str(tmp_path), "stem": "bad"},
        {"path": "good.srt", "subtitles": subtitles, "translations": {}, "output_dir": str(tmp_path), "stem": "good"},
    ]

    def write(path, content):
        if path.endswith("bad.srt"):
            raise OSError("disk full")
        written.append(path)

    monkeypatch.setattr("gui.worker.write_srt", write)
    worker = BatchExportWorker(tasks)
    worker.file_error_signal.connect(lambda path, error: failures.append((path, error)))
    worker.run()

    assert failures == [("bad.srt", "disk full")]
    assert len(written) == 1


def test_batch_export_worker_packages_matching_files_with_boundaries(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    source = output_dir / "ep01.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    sidecar = output_dir / "ep01.jpg"
    sidecar.write_bytes(b"cover")
    unmatched = output_dir / "ep010.jpg"
    unmatched.write_bytes(b"other")
    completed = []
    worker = BatchExportWorker([
        {
            "path": str(source),
            "subtitles": [],
            "translations": {},
            "output_dir": str(output_dir),
            "stem": "ep01",
            "source_stem": "ep01",
            "package_export": True,
            "protected_paths": [str(source)],
        }
    ])
    worker.file_done_signal.connect(
        lambda path, output, moved_paths: completed.append((path, output, moved_paths))
    )

    worker.run()

    package_dir = output_dir / "ep01"
    assert completed[0][1] == str(package_dir / "译文_ep01.srt")
    assert (package_dir / "译文_ep01.srt").exists()
    assert (package_dir / "ep01.srt").read_text(encoding="utf-8") == _MINIMAL_SRT
    assert not (package_dir / "ep01 - 副本（1）.srt").exists()
    assert (package_dir / "ep01.jpg").read_bytes() == b"cover"
    assert not source.exists()
    assert not sidecar.exists()
    assert unmatched.read_bytes() == b"other"
    assert completed[0][2][str(source.resolve())] == str(
        package_dir / "ep01.srt"
    )


def test_batch_export_worker_reuses_package_directory_without_overwriting(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    source = output_dir / "ep01.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    sidecar = output_dir / "ep01.jpg"
    sidecar.write_bytes(b"new")
    package_dir = output_dir / "ep01"
    package_dir.mkdir()
    (package_dir / "keep.txt").write_text("keep", encoding="utf-8")
    (package_dir / "ep01.jpg").write_bytes(b"old")
    worker = BatchExportWorker([
        {
            "path": str(source),
            "subtitles": [],
            "translations": {},
            "output_dir": str(output_dir),
            "stem": "translated_ep01",
            "source_stem": "ep01",
            "package_export": True,
            "protected_paths": [str(source)],
        }
    ])

    worker.run()

    assert (package_dir / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (package_dir / "ep01.jpg").read_bytes() == b"old"
    assert (package_dir / "ep01 - 副本（1）.jpg").read_bytes() == b"new"
    assert (package_dir / "translated_ep01.srt").exists()
    assert not (output_dir / "ep01_1").exists()


def test_batch_export_worker_without_pack_keeps_flat_output(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    source = output_dir / "ep01.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    sidecar = output_dir / "ep01.jpg"
    sidecar.write_bytes(b"cover")
    worker = BatchExportWorker([
        {
            "path": str(source),
            "subtitles": [],
            "translations": {},
            "output_dir": str(output_dir),
            "stem": "translated_ep01",
            "package_export": False,
        }
    ])

    worker.run()

    assert (output_dir / "translated_ep01.srt").exists()
    assert source.exists()
    assert sidecar.exists()
    assert not (output_dir / "ep01").exists()


def test_package_export_write_failure_does_not_move_original_files(
    monkeypatch, tmp_path
):
    source = tmp_path / "episode.srt"
    sidecar = tmp_path / "episode.jpg"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    sidecar.write_bytes(b"cover")
    monkeypatch.setattr(
        "gui.worker.write_srt",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    worker = BatchExportWorker([{
        "path": str(source),
        "subtitles": [],
        "translations": {},
        "output_dir": str(tmp_path),
        "stem": "translated_episode",
        "source_stem": "episode",
        "package_export": True,
        "protected_paths": [str(source)],
    }])

    worker.run()

    assert source.is_file()
    assert sidecar.is_file()
    package_dir = tmp_path / "episode"
    assert not package_dir.exists() or list(package_dir.iterdir()) == []


def test_package_export_reports_source_left_in_package_when_rollback_fails(
    monkeypatch, tmp_path
):
    source = tmp_path / "episode.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    real_move = shutil.move

    def move_then_fail_source(src, dst):
        src_path = Path(src)
        dst_path = Path(dst)
        if src_path.parent.name == "episode" and dst_path == source.resolve():
            raise OSError("rollback blocked")
        result = real_move(src, dst)
        if src_path == source.resolve():
            raise OSError("move reported failure after moving source")
        return result

    monkeypatch.setattr("gui.worker.shutil.move", move_then_fail_source)
    failures = []
    worker = BatchExportWorker([{
        "path": str(source),
        "subtitles": [],
        "translations": {},
        "output_dir": str(tmp_path),
        "stem": "translated_episode",
        "source_stem": "episode",
        "package_export": True,
        "protected_paths": [str(source)],
    }])
    worker.file_failure_signal.connect(lambda path, report: failures.append((path, report)))

    worker.run()

    residual_source = tmp_path / "episode" / "episode.srt"
    assert not source.exists()
    assert residual_source.exists()
    assert failures[0][1]["moved_paths"] == {
        str(source.resolve()): str(residual_source.resolve())
    }
    assert str(residual_source.resolve()) in failures[0][1]["residual_paths"]


def test_main_window_applies_residual_package_path_from_structured_failure(
    translation_workspace, tmp_path
):
    source = tmp_path / "episode.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    residual = tmp_path / "episode" / "episode.srt"
    residual.parent.mkdir()
    source.replace(residual)
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(residual)])
    # Model the queue still holding the pre-export source path.
    window.translation_controller._document_manager.relocate_paths({str(residual): str(source)})

    window.translation_controller._on_batch_export_file_error(
        str(source),
        {
            "error": "rollback blocked",
            "moved_paths": {str(source): str(residual)},
            "residual_paths": [str(residual)],
        },
        automatic=False,
    )
    window.translation_controller._apply_deferred_pack_path_moves()

    assert window.translation_controller._document_manager.paths() == [str(residual)]


def test_pending_package_moves_survive_the_next_batch(translation_workspace, tmp_path):
    """A round that starts before the moves land must not discard them.

    打包导出 reports its move while an export worker is still running, so the
    move sits pending.  Starting the next round resets that round's export
    accounting -- but a filesystem move is not accounting: dropping it strands
    the queue on a path that no longer exists for the rest of the session.
    """
    source = tmp_path / "episode.srt"
    package = tmp_path / "episode"
    package.mkdir()
    moved = package / "episode.srt"
    moved.write_text(_MINIMAL_SRT, encoding="utf-8")
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(moved)])
    # Model the queue still holding the pre-export source path.
    window.translation_controller._document_manager.relocate_paths({str(moved): str(source)})
    window.translation_controller._batch_export_workers.add(object())
    window.translation_controller._on_batch_export_file_done(
        str(source),
        str(package / "translated_episode.srt"),
        {str(source): str(moved)},
        automatic=True,
    )
    assert window.translation_controller._batch_pack_moved_paths == {str(source): str(moved)}

    window.translation_controller._prepare_batch_auto_export_tracking({})

    window.translation_controller._batch_export_workers.clear()
    window.translation_controller._apply_deferred_pack_path_moves()
    assert window.translation_controller._document_manager.paths() == [str(moved)]


def test_batch_export_tasks_snapshot_pack_setting(translation_workspace, tmp_path):
    source = tmp_path / "ep01.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(source)])
    document = window.translation_controller._document_manager.get(str(source.resolve()))
    assert document is not None
    document.translations = {1: "你好", 2: "世界"}

    window.chk_pack_export.setChecked(False)
    flat_task = window.translation_controller._make_batch_export_tasks(
        [str(source.resolve())], str(tmp_path), {}, [str(source.resolve())]
    )[0]
    window.chk_pack_export.setChecked(True)
    packed_task = window.translation_controller._make_batch_export_tasks(
        [str(source.resolve())], str(tmp_path), {}, [str(source.resolve())]
    )[0]

    assert flat_task["package_export"] is False
    assert packed_task["package_export"] is True
    assert packed_task["source_stem"] == "ep01"
    assert packed_task["protected_paths"] == [str(source.resolve())]


@pytest.mark.serial
def test_concurrent_package_exports_allocate_unique_paths(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first_source = tmp_path / "first" / "episode.srt"
    second_source = tmp_path / "second" / "episode.srt"
    first_source.parent.mkdir()
    second_source.parent.mkdir()
    first_source.write_text(_MINIMAL_SRT, encoding="utf-8")
    second_source.write_text(_MINIMAL_SRT, encoding="utf-8")
    workers = [
        BatchExportWorker([
            {
                "path": str(source),
                "subtitles": [],
                "translations": {},
                "output_dir": str(output_dir),
                "stem": "episode",
                "source_stem": "episode",
                "package_export": True,
                "protected_paths": [str(source)],
            }
        ])
        for source in (first_source, second_source)
    ]
    threads = [threading.Thread(target=worker.run) for worker in workers]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    package_dir = output_dir / "episode"
    assert all(not thread.is_alive() for thread in threads)
    assert (package_dir / "译文_episode.srt").exists()
    assert (package_dir / "译文_episode - 副本（1）.srt").exists()


def test_pack_export_moves_active_queue_path(translation_workspace, tmp_path):
    source = tmp_path / "ep01.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(source)])
    window.translation_controller._switch_to_batch_file(str(source.resolve()))
    document = window.translation_controller._document_manager.get(str(source.resolve()))
    assert document is not None
    document.translations = {1: "你好", 2: "世界"}
    window.chk_pack_export.setChecked(True)
    tasks = window.translation_controller._make_batch_export_tasks(
        [str(source.resolve())], str(tmp_path), {}, [str(source.resolve())]
    )
    completed = []
    worker = BatchExportWorker(tasks)
    worker.file_done_signal.connect(
        lambda path, output, moved_paths: completed.append((path, output, moved_paths))
    )

    worker.run()
    window.translation_controller._on_batch_export_file_done(*completed[0], automatic=False)

    moved_source = str(tmp_path / "ep01" / "ep01.srt")
    assert window.translation_controller._document_manager.paths() == [moved_source]
    assert window.translation_controller._document_manager.active_path == moved_source
    assert window.translation_controller._document.path == moved_source
    assert window.workspace_page.translation_document_title_label.toolTip() == moved_source


def test_retranslate_error_does_not_block_main_window(translation_workspace, monkeypatch):
    """A retry failure must leave the main window usable without dismissing a modal."""
    modal_exec_calls = []

    def fake_ask(*args, **kwargs):
        modal_exec_calls.append(True)
        return False

    monkeypatch.setattr("gui.translation_workspace_controller.ask", fake_ask)
    translation_workspace.translation_controller._on_retranslate_error("API retry exhausted")

    assert modal_exec_calls == []


def test_close_while_translating_does_not_block_main_window(
    isolated_main_window, monkeypatch
):
    """Closing during translation must be rejected without opening a modal."""
    modal_exec_calls = []

    class RunningWorker:
        def __init__(self):
            self.stopped = False

        def isRunning(self):
            return True

        def stop(self):
            self.stopped = True

    def fake_ask(*args, **kwargs):
        modal_exec_calls.append(True)
        return False

    monkeypatch.setattr("gui.main_window.ask", fake_ask)
    monkeypatch.setattr("gui.translation_workspace_controller.ask", fake_ask)
    controller = isolated_main_window.translation_controller
    for owner, worker_attr in (
        (controller, "_worker"),
        (isolated_main_window, "_check_worker"),
        (controller, "_batch_worker"),
        (controller, "_retranslate_worker"),
    ):
        setattr(owner, worker_attr, RunningWorker())
        event = QCloseEvent()
        isolated_main_window.closeEvent(event)
        setattr(owner, worker_attr, None)

        assert event.isAccepted() is False

    export_worker = RunningWorker()
    isolated_main_window.translation_controller._batch_export_workers.add(export_worker)
    event = QCloseEvent()
    isolated_main_window.closeEvent(event)
    isolated_main_window.translation_controller._batch_export_workers.discard(export_worker)

    assert event.isAccepted() is False
    assert modal_exec_calls == []


def test_informational_messages_do_not_use_modal_exec():
    """Only decision dialogs and editors may retain modal execution."""
    trees = [
        ast.parse(textwrap.dedent(inspect.getsource(owner)))
        for owner in (MainWindow, TranslationWorkspaceController)
    ]
    direct_modal_messages = [
        node
        for tree in trees
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "exec"
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Name)
        and node.func.value.func.id == "MessageBox"
    ]

    assert direct_modal_messages == []
    for owner in (MainWindow, TranslationWorkspaceController):
        assert "QEventLoop" not in inspect.getsource(owner)


#: 没有原生窗口的 qfluentwidgets 对话框基类。见 `gui/fluent_dialogs.py`：宿主 HWND
#: 一旦 `WS_DISABLED`，它们就变成点不动也关不掉的死框。
_WINDOWLESS_DIALOG_BASES = {"MessageBox", "MessageBoxBase", "MaskDialogBase"}
#: 这两个模块本身就是那套护栏的实现，允许提到被禁用的名字。
_DIALOG_GUARD_EXEMPT = {"fluent_dialogs.py", "window_input_watchdog.py"}


def _gui_python_files():
    root = Path(__file__).resolve().parent.parent / "gui"
    return [p for p in root.rglob("*.py") if p.name not in _DIALOG_GUARD_EXEMPT]


def test_no_windowless_dialog_is_used_anywhere_in_gui():
    """整个 gui/ 不准再出现 MaskDialogBase 系的对话框。

    实测过的失效模式：主窗口被置成 `WS_DISABLED`（原生模态没把 `EnableWindow` 还
    回来）时，Windows 丢弃发往它**及其全部子控件**的输入。`MessageBox` /
    `MessageBoxBase` 是主窗口的子控件而不是独立窗口，于是整个弹窗既点不动、也关不
    掉、Esc 也无效——用户只能杀进程。确认框一律走 `gui.fluent_dialogs.ask`。
    """
    offenders = []
    for path in _gui_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            # 直接构造：MessageBox(...)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in _WINDOWLESS_DIALOG_BASES:
                    offenders.append(f"{path.name}:{node.lineno} 构造 {node.func.id}")
            # 继承：class X(MessageBoxBase)
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    name = getattr(base, "id", None) or getattr(base, "attr", None)
                    if name in _WINDOWLESS_DIALOG_BASES:
                        offenders.append(f"{path.name}:{node.lineno} 继承 {name}")

    assert offenders == [], "改用 gui.fluent_dialogs.ask / ConfirmDialog: " + "; ".join(
        offenders
    )


def test_native_modals_go_through_the_input_guard():
    """原生模态（QFileDialog / dialog.exec()）必须走带出口校验的封装。

    它们是「`EnableWindow(FALSE)` 没还回来」的来源。`gui.fluent_dialogs.FileDialog`
    与 `exec_modal` 在模态退出时就地校验宿主窗口的 Win32 启用状态，并把现场记进
    `window_input_watchdog` 的模态流水，故障时能直接指认是哪个对话框漏的。
    """
    offenders = []
    for path in _gui_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            owner = node.func.value
            # QFileDialog.getOpenFileName(...) 等四个静态入口
            if isinstance(owner, ast.Name) and owner.id == "QFileDialog":
                offenders.append(
                    f"{path.name}:{node.lineno} QFileDialog.{node.func.attr}"
                )
            # 任意 <dialog>.exec()。放过三类：`app.exec()`（事件循环本身）、
            # `self.exec()`（封装内部那次）、以及 `menu.exec()`——QMenu 走的是
            # popup 抓取而不是 EnableWindow 模态，不在本条护栏的范围里。
            elif node.func.attr == "exec" and isinstance(owner, ast.Name):
                if owner.id not in {"app", "self", "menu"}:
                    offenders.append(f"{path.name}:{node.lineno} {owner.id}.exec()")

    assert offenders == [], (
        "改用 gui.fluent_dialogs.FileDialog / exec_modal: " + "; ".join(offenders)
    )


def _seed_filename_submission_title(window, subtitle_path: str, translated_title: str):
    page = window.bili_upload_page
    window.target_lang_combo.setCurrentText("Simplified Chinese")
    record = page.session.create_manual(subtitle_path.replace(".srt", ".mp4"))
    page.session.set_media_context(
        record.record_id, target_language="Simplified Chinese"
    )
    page.session.update_source_edits(
        record.record_id, translated_title=translated_title
    )
    return record


def _forbid_filename_translation(*_args, **_kwargs):
    raise AssertionError("export filename lookup must not start a translation worker")


def test_filename_translation_runs_without_modal_window(isolated_main_window, monkeypatch):
    path = "C:/media/clip.srt"
    _seed_filename_submission_title(isolated_main_window, path, "片名译稿")
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker, "start", _forbid_filename_translation
    )
    monkeypatch.setattr("gui.worker.translate_filename", _forbid_filename_translation)
    isolated_main_window.chk_translate_filename.setChecked(True)
    translated_stems = []

    isolated_main_window.translation_controller._request_translated_stems([path], translated_stems.append)

    assert QApplication.activeModalWidget() is None
    assert translated_stems == [{path: "片名译稿_clip"}]


def test_missing_submission_title_uses_distinct_translation_stem(
    isolated_main_window, monkeypatch
):
    path = "C:/media/clip.srt"
    _seed_filename_submission_title(isolated_main_window, path, "")
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker, "start", _forbid_filename_translation
    )
    monkeypatch.setattr("gui.worker.translate_filename", _forbid_filename_translation)
    isolated_main_window.chk_translate_filename.setChecked(True)
    translated_stems = []

    isolated_main_window.translation_controller._request_translated_stems([path], translated_stems.append)

    assert translated_stems == [{path: "译文_clip"}]


@pytest.mark.parametrize(
    ("translated_title", "expected"),
    [("", "译文_clip"), ('<>:\\|?*', "译文_clip"), ("clip", "clip_clip")],
)
def test_filename_title_is_cleaned_and_original_title_is_allowed(
    isolated_main_window, monkeypatch, translated_title, expected
):
    path = "C:/media/clip.srt"
    _seed_filename_submission_title(isolated_main_window, path, translated_title)
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker, "start", _forbid_filename_translation
    )
    monkeypatch.setattr("gui.worker.translate_filename", _forbid_filename_translation)
    isolated_main_window.chk_translate_filename.setChecked(True)
    translated_stems = []

    isolated_main_window.translation_controller._request_translated_stems([path], translated_stems.append)

    assert translated_stems == [{path: expected}]
    assert not any(char in translated_stems[0][path] for char in '<>:"/\\|?*')


def test_disabled_filename_translation_uses_fallback_even_with_submission_title(
    isolated_main_window, monkeypatch
):
    path = "C:/media/clip.srt"
    _seed_filename_submission_title(isolated_main_window, path, "片名译稿")
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker, "start", _forbid_filename_translation
    )
    monkeypatch.setattr("gui.worker.translate_filename", _forbid_filename_translation)
    isolated_main_window.chk_translate_filename.setChecked(False)
    translated_stems = []

    isolated_main_window.translation_controller._request_translated_stems([path], translated_stems.append)

    assert translated_stems == [{path: "译文_clip"}]


def test_filename_title_updates_immediately_without_terms_or_cached_results(
    isolated_main_window, monkeypatch
):
    path = "C:/media/clip.srt"
    record = _seed_filename_submission_title(isolated_main_window, path, "Show Ada")
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker, "start", _forbid_filename_translation
    )
    monkeypatch.setattr("gui.worker.translate_filename", _forbid_filename_translation)
    isolated_main_window.glossary.set_items([Rule(source="Show", target="节目")])
    isolated_main_window.proper_noun_manager.set_items([
        ProperNounEntry(source="Ada", target="艾达"),
    ])
    isolated_main_window.chk_translate_filename.setChecked(True)
    first = []
    isolated_main_window.translation_controller._request_translated_stems([path], first.append)

    isolated_main_window.bili_upload_page.session.update_source_edits(
        record.record_id, translated_title="更新后的 Show 标题"
    )
    second = []
    isolated_main_window.translation_controller._request_translated_stems([path], second.append)

    assert first == [{path: "Show Ada_clip"}]
    assert second == [{path: "更新后的 Show 标题_clip"}]


@pytest.mark.serial
def test_theme_toggle_switches_and_persists_selected_theme(qtbot, isolated_persistent_storage):
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    previous_theme = qconfig.themeMode.value
    window = None
    try:
        apply_fluent_theme(app, Theme.DARK)
        window = MainWindow()
        qtbot.addWidget(window)

        assert window.theme_toggle_button.text() == "开灯"
        window._toggle_theme()
        assert qconfig.themeMode.value == Theme.LIGHT
        assert window.theme_toggle_button.text() == "关灯"
        assert window._current_theme_value() == "light"
        window._save_ui_settings()
        data = UserSettingsStore().load()
        assert data["theme"] == "light"
    finally:
        if window is not None:
            window.close()
        apply_fluent_theme(app, previous_theme)


def test_drop_file_signal(isolated_main_window, tmp_path):
    srt_path = tmp_path / "sample.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    window = isolated_main_window
    workspace = window.workspace_page

    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(str(srt_path))])

    event = _make_drop_event(md)

    # `dropEvent` 是同步发射：直接连一个槽收结果，不必进事件循环等信号。
    # 原来那句「等信号 + 2000ms 超时」是 parallel lane 里唯一剩下的等信号点，
    # 在 worker 争抢 CPU 时是一个没有必要承担的超时竞态。
    emitted: list = []
    workspace.filesDropped.connect(emitted.append)

    workspace.dropEvent(event)

    assert emitted, "dropEvent 没有发出 filesDropped，下面的断言会恒真"
    emitted_paths = [str(Path(p).resolve()) for p in emitted[0]]
    assert emitted_paths == [str(srt_path.resolve())]
    assert window.translation_controller._document_manager.paths() == [str(srt_path.resolve())]


@pytest.mark.serial
def test_each_dialog_opens(qtbot, monkeypatch):
    monkeypatch.setattr(
        "core.llm.client.LLMClient.list_models", lambda self, timeout=10: []
    )

    configs = APIConfig.load()
    dialogs_to_test = [
        lambda: ApiSettingsForm(config=APIConfig.load()),
        lambda: GlossaryDialog(glossary=GlossaryManager()),
        lambda: ProperNounDialog(manager=ProperNounManager()),
        lambda: TermTableDialog(
            manager=ProperNounManager(),
            column_labels=["源", "目标"],
            title="t",
        ),
    ]

    for factory in dialogs_to_test:
        dlg = factory()
        qtbot.addWidget(dlg)
        dlg.show()
        qtbot.waitExposed(dlg, timeout=1000)
        dlg.close()
        qtbot.wait(50)
        assert not dlg.isVisible()


def test_whisper_page_serializes_common_settings(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.apply_settings({
        "output": "D:/out",
        "backend": "cpu",
        "max_parallel_jobs": 3,
        "vad": {
            "enabled": False,
            "threshold": 0.7,
            "speech_pad_ms": 220,
            "model": "D:/vad.bin",
        },
        "timestamp_repair": {
            "enabled": False,
            "min_duration_ms": 1200,
            "max_duration_ratio": 3.5,
        },
        "srt_postprocess": {
            "remove_punctuation_only_cues": False,
            "remove_trailing_period": False,
        },
        "whisper_cli": {
            "model": "ggml-large-v3.bin",
            "language": "ja",
            "translate": True,
            "output_format": "vtt",
            "print_progress": False,
            "threads": 8,
        },
        "auto_import": {
            "folder": "D:/watch",
            "trigger_mode": 1,
            "interval_sec": 60,
        },
        "auto_translate_results": True,
    })

    data = page.serialize_settings()

    assert data["output"] == "D:/out"
    assert data["backend"] == "cpu"
    assert data["max_parallel_jobs"] == 3
    assert data["whisper_cli"]["model"] == "ggml-large-v3.bin"
    assert data["whisper_cli"]["language"] == "ja"
    assert data["whisper_cli"]["translate"] is True
    assert data["whisper_cli"]["output_format"] == "vtt"
    assert data["whisper_cli"]["print_progress"] is False
    assert data["whisper_cli"]["threads"] == 8
    assert data["vad"]["enabled"] is False
    assert data["vad"]["threshold"] == 0.7
    assert data["vad"]["speech_pad_ms"] == 220
    assert data["vad"]["model"] == "D:/vad.bin"
    assert data["timestamp_repair"]["enabled"] is False
    assert data["timestamp_repair"]["min_duration_ms"] == 1200
    assert data["timestamp_repair"]["max_duration_ratio"] == 3.5
    assert data["srt_postprocess"]["remove_punctuation_only_cues"] is False
    assert data["srt_postprocess"]["remove_trailing_period"] is False
    assert data["auto_import"]["trigger_mode"] == 1
    assert data["auto_translate_results"] is True


def test_whisper_page_uses_two_workspaces_and_model_settings_pages(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    assert set(page._subpages) == {
        "task", "text-task", "settings", "qwen-settings", "text-settings", "quality", "advanced", "auto-import"
    }
    assert page.subpage_stack.count() == 8
    assert page._subpages["text-task"].isAncestorOf(page.text_input_list)
    assert page._subpages["text-settings"].isAncestorOf(
        page.speech_backend_settings.text_setting_controls["language"]
    )
    assert page.subpage_stack.currentWidget() is page._subpages["task"]
    assert page._subpages["task"].isAncestorOf(page.input_list)
    assert page._subpages["task"].isAncestorOf(page.log_area)
    assert page._subpages["settings"].isAncestorOf(page.model_edit)
    assert page._subpages["quality"].isAncestorOf(page.vad_enabled_check)
    assert page._subpages["quality"].isAncestorOf(page.punctuation_filter_check)
    assert page._subpages["quality"].isAncestorOf(page.remove_trailing_period_check)
    assert page._subpages["advanced"].isAncestorOf(page._advanced_cli_widgets["threads"])
    assert page._subpages["auto-import"].isAncestorOf(page.auto_import_edit)
    assert page._subpages["auto-import"].isAncestorOf(page.auto_translate_results_check)
    assert page.sub_navigation.items["auto-import"].text() == "自动化设置"
    from gui.setting_cards import FormSettingSection
    assert any(
        group.titleLabel.text() == "自动化设置"
        for group in page.findChildren(FormSettingSection)
    )
    assert page.auto_translate_results_check.isChecked() is True

    page.sub_navigation.items["quality"].click()

    assert page.subpage_stack.currentWidget() is page._subpages["quality"]
    assert page.sub_navigation.currentRouteKey() == "quality"


def test_whisper_start_button_reads_input_list(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    assert not page.start_btn.isEnabled()
    page._start()

    assert "[错误] 请先添加输入文件。" in page.log_area.toPlainText()


def test_ansi_log_renders_xterm_colors_without_escape_sequences(qtbot):
    editor = QTextEdit()
    qtbot.addWidget(editor)

    append_ansi_log(editor, "before \x1b[38;5;71mgreen\x1b[0m after")

    assert editor.toPlainText() == "before green after"
    assert "\x1b" not in editor.toPlainText()
    assert "#5faf5f" in editor.toHtml().lower()


def test_whisper_page_log_renders_ansi_colors(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    page._append_log("[whisper-cli:out] \x1b[38;5;160m$\x1b[0m100 million")

    assert page.log_area.toPlainText() == "[whisper-cli:out] $100 million"
    assert "\x1b" not in page.log_area.toPlainText()
    assert "#d70000" in page.log_area.document().toHtml().lower()


class _FakeStderrProcess(QObject):
    """Minimal QProcess stderr surface for page-level stream tests."""

    def __init__(self, chunks: list[bytes]):
        super().__init__()
        self._chunks = deque(chunks)

    def readAllStandardError(self):  # noqa: N802 - mimic Qt API
        from PyQt5.QtCore import QByteArray

        return QByteArray(self._chunks.popleft() if self._chunks else b"")


def test_whisper_logs_are_scoped_by_absolute_input_path(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    first = tmp_path / "first" / "same.wav"
    second = tmp_path / "second" / "same.wav"
    first.parent.mkdir()
    second.parent.mkdir()
    page._add_input_paths([str(first), str(second)], probe_metadata=False)
    first_job = {"input": str(first), "prefix": "[same.wav] "}
    second_job = {"input": str(second), "prefix": "[same.wav] "}
    first_process = _FakeStderrProcess([b"first task\n"])
    second_process = _FakeStderrProcess([b"second task\n"])
    page._jobs = {first_process: first_job, second_process: second_job}
    current = [first_process]
    monkeypatch.setattr(page, "sender", lambda: current[0])

    page._on_stderr()
    current[0] = second_process
    page._on_stderr()

    assert list(page._job_views[str(first.resolve())]["log"]) == ["first task"]
    assert list(page._job_views[str(second.resolve())]["log"]) == ["second task"]


def test_whisper_stderr_residual_waits_for_a_complete_line(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    job = {"input": "residual.wav", "prefix": "[residual.wav] "}
    process = _FakeStderrProcess([b"abc", b"def\n"])
    page._jobs = {process: job}
    monkeypatch.setattr(page, "sender", lambda: process)

    page._on_stderr()
    assert page.log_area.toPlainText() == ""
    page._on_stderr()

    assert page.log_area.toPlainText() == "[residual.wav] abcdef"
    assert list(page._job_views[os.path.abspath("residual.wav")]["log"]) == ["abcdef"]


def test_whisper_stderr_keeps_crlf_lines_and_flushes_final_carriage_return(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    job = {"input": "progress.wav", "prefix": "[progress.wav] "}

    page._consume_stderr(job, "progress =  45%\r\n")
    page._consume_stderr(job, "progress = 100%\r")
    page._flush_stderr_residual(job)

    assert page.log_area.toPlainText().splitlines() == [
        "[progress.wav] progress =  45%",
        "[progress.wav] progress = 100%",
    ]
    assert page._job_views[os.path.abspath("progress.wav")]["progress"] == 100


def test_whisper_progress_updates_task_item_text(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "progress.wav"
    page._add_input_paths([str(path)], probe_metadata=False)
    job = {"input": str(path), "prefix": "[progress.wav] "}
    page._set_job_state(str(path), "running", progress=0)

    page._consume_stderr(job, "progress =  45%\n")

    assert "转录中" in page._job_item_text(str(path))
    assert "(45%)" in page._job_item_text(str(path))


def test_whisper_selected_task_shows_only_its_log_then_all_logs(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    page._add_input_paths([str(first), str(second)], probe_metadata=False)
    page._append_log("first task", prefix="[first.wav] ", job={"input": str(first)})
    page._append_log("second task", prefix="[second.wav] ", job={"input": str(second)})

    page.input_list.setCurrentRow(1)

    assert "second task" in page.log_area.toPlainText()
    assert "first task" not in page.log_area.toPlainText()
    page.show_all_logs_btn.click()
    assert "first task" in page.log_area.toPlainText()
    assert "second task" in page.log_area.toPlainText()


def test_whisper_page_level_messages_stay_visible_in_a_scoped_log_view(
    qtbot, tmp_path
):
    """页面级提示（校验错误、保存失败……）不属于任何单任务视图，必须始终可见。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    page._add_input_paths([str(first), str(second)], probe_metadata=False)
    page.input_list.setCurrentRow(0)
    assert page._log_scope == os.path.abspath(str(first))
    page.log_area.clear()

    page._append_log("[错误] 输出目录不存在或不是目录：")

    assert "[错误] 输出目录不存在或不是目录：" in page.log_area.toPlainText()

    # 正向对照：别的任务的日志在本视图里仍然不可见。
    page._append_log("second task", prefix="[second.wav] ", job={"input": str(second)})
    assert "second task" not in page.log_area.toPlainText()


def test_whisper_start_without_inputs_tells_the_user_in_a_scoped_view(qtbot, tmp_path):
    """`_start` 的失败分支只写日志：日志被过滤掉就等于界面毫无反应。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "only.wav"
    media.write_bytes(b"x")
    page._add_input_paths([str(media)], probe_metadata=False)
    page.input_list.setCurrentRow(0)
    page.output_edit.setText(str(tmp_path / "does-not-exist"))
    page.log_area.clear()

    page._start()

    assert "输出目录不存在或不是目录" in page.log_area.toPlainText()


def test_whisper_reselecting_a_task_after_show_all_rescopes_the_log(qtbot, tmp_path):
    """显示全部 must also drop the row highlight.

    ``currentItemChanged`` is the only route back into a scoped view and Qt
    never re-emits it for a row that is already current, so leaving the row
    selected made clicking it again a no-op.
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    first = tmp_path / "first.wav"
    page._add_input_paths([str(first), str(tmp_path / "second.wav")], probe_metadata=False)
    page._append_log("first task", prefix="[first.wav] ", job={"input": str(first)})

    page.input_list.setCurrentRow(0)
    page.show_all_logs_btn.click()
    assert page.input_list.currentItem() is None
    page.input_list.setCurrentRow(0)

    assert page._log_scope == os.path.abspath(str(first))
    assert "first task" in page.log_area.toPlainText()


def test_whisper_removing_an_unrelated_input_keeps_the_log_scope(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    scoped = tmp_path / "scoped.wav"
    other = tmp_path / "other.wav"
    page._add_input_paths([str(scoped), str(other)], probe_metadata=False)
    page.input_list.setCurrentRow(0)

    page.input_list.clearSelection()
    page.input_list.item(1).setSelected(True)
    page._remove_selected_inputs()

    assert page.input_list.count() == 1
    assert page._log_scope == os.path.abspath(str(scoped))


def test_whisper_remove_selected_inputs_without_selection_is_a_noop(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    scoped = tmp_path / "scoped.wav"
    page._add_input_paths([str(scoped), str(tmp_path / "other.wav")], probe_metadata=False)
    page.input_list.setCurrentRow(0)
    page.input_list.clearSelection()

    page._remove_selected_inputs()

    assert page.input_list.count() == 2
    assert page._log_scope == os.path.abspath(str(scoped))


def test_whisper_logging_alone_does_not_lock_the_queue(qtbot, tmp_path):
    """The busy guard reads live jobs, not the display cache.

    ``_append_log`` mints a ``_job_views`` entry through ``setdefault``; when
    the guard read that cache, one logged line marked the input ``queued``
    forever and 清空/删除 refused for the rest of the session.
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "logged.wav"
    page._add_input_paths([str(media)], probe_metadata=False)
    page._append_log("stray line", prefix="[logged.wav] ", job={"input": str(media)})

    page._clear_inputs()

    assert page.input_list.count() == 0


def test_whisper_running_or_queued_inputs_block_removal(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    running = tmp_path / "running.wav"
    queued = tmp_path / "queued.wav"
    page._add_input_paths([str(running), str(queued)], probe_metadata=False)
    page._jobs = {object(): {"input": str(running), "prefix": "[running.wav] "}}
    page._pending_inputs.append(str(queued))

    page._clear_inputs()
    assert page.input_list.count() == 2

    page.input_list.item(0).setSelected(True)
    page._remove_selected_inputs()
    assert page.input_list.count() == 2

    page._jobs = {}
    page._pending_inputs.clear()
    page._clear_inputs()
    assert page.input_list.count() == 0


def test_whisper_clear_keeps_busy_rows_and_drops_the_rest(qtbot, tmp_path):
    """清空 used to refuse outright, which is useless in a long watch session."""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    running = tmp_path / "running.wav"
    finished = tmp_path / "finished.wav"
    page._add_input_paths([str(running), str(finished)], probe_metadata=False)
    page._set_job_state(str(finished), "done")
    page._jobs = {object(): {"input": str(running), "prefix": "[running.wav] "}}

    page._clear_inputs()

    assert page.input_list.count() == 1
    assert page.input_list.item(0).data(Qt.UserRole) == os.path.abspath(str(running))
    assert os.path.abspath(str(finished)) not in page._job_views


def test_whisper_start_never_orphans_producer_launched_jobs(qtbot, monkeypatch, tmp_path):
    """开始转录 while a producer's job runs used to drop its QProcess reference.

    ``_apply_discovered`` and ``import_and_transcribe_media`` start jobs without
    going through ``_start``, so ``self._jobs = {}`` in ``_start`` orphaned a
    live whisper-cli: no stderr, no cleanup, no way to stop it, and the same
    input launched a second time onto the output file it was still writing.
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    running = tmp_path / "running.wav"
    running.write_bytes(b"RIFF")
    later = tmp_path / "later.wav"
    later.write_bytes(b"RIFF")
    live_process = object()
    page._jobs = {live_process: {"input": str(running), "prefix": "[running.wav] "}}
    page._started_inputs.add(os.path.abspath(str(running)))
    page._add_input_paths([str(running), str(later)], probe_metadata=False)
    launched = []
    monkeypatch.setattr(page, "_launch_job", lambda path: launched.append(path))

    # Exercise the queue boundary directly; the running UI exposes Stop.
    page._start()

    assert live_process in page._jobs
    assert launched == [os.path.abspath(str(later))]
    assert page.start_btn.isEnabled() is False
    assert page.stop_btn.isEnabled() is True


def test_whisper_run_buttons_follow_producer_started_work(qtbot, tmp_path):
    """停止 stayed greyed out for everything a producer started after a drain."""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "watched.wav"

    page._enqueue_pending_inputs([str(media)])

    assert page.start_btn.isEnabled() is False
    assert page.stop_btn.isEnabled() is True

    page._pending_inputs.clear()
    page._finish_job()

    assert page.start_btn.isEnabled() is False  # There are no input rows.
    assert page.stop_btn.isEnabled() is False


def test_whisper_enqueue_refuses_inputs_a_job_already_owns(qtbot, tmp_path):
    """``_started_inputs`` had no writer, so its dedup guard was dead code."""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    running = tmp_path / "running.wav"
    normalized = os.path.abspath(str(running))
    page._jobs = {object(): {"input": str(running), "prefix": "[running.wav] "}}
    page._set_job_state(str(running), "running", progress=42)

    page._enqueue_pending_inputs([str(running)])

    assert not page._pending_inputs
    assert page._job_views[normalized]["state"] == "running"
    assert page._job_views[normalized]["progress"] == 42

    page._jobs = {}
    page._started_inputs.add(normalized)
    page._enqueue_pending_inputs([str(running)])

    assert not page._pending_inputs


def test_whisper_launch_job_records_started_input_and_locks_controls(
    qtbot, monkeypatch, tmp_path
):
    started_commands = []

    class _FakeProcess(QProcess):
        def start(self, program, arguments=None, mode=None):  # noqa: D102
            started_commands.append((program, arguments))

    monkeypatch.setattr(
        "gui.pages.whisper_transcribe_page.QProcess", _FakeProcess
    )
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "launched.wav"
    media.write_bytes(b"RIFF")
    page.output_edit.setText(str(tmp_path))
    page._settings_snapshot = page.serialize_settings()

    page._launch_job(str(media))

    try:
        assert started_commands
        assert os.path.abspath(str(media)) in page._started_inputs
        assert page.start_btn.isEnabled() is False
        assert page.stop_btn.isEnabled() is True
        assert page.save_btn.isEnabled() is False
    finally:
        for job in list(page._jobs.values()):
            page._cleanup_job_runtime_artifacts(job)
        page._jobs.clear()


def _fake_whisper_launcher(page, launched: list):
    """登记一个假 job，替代真正的 whisper-cli QProcess。"""

    def _launch(path: str) -> None:
        normalized = os.path.abspath(path)
        launched.append(normalized)
        page._jobs[object()] = {
            "input": normalized,
            "prefix": f"[{os.path.basename(normalized)}] ",
            "job_token": f"token-{len(launched)}",
            "stop_requested": False,
        }
        page._started_inputs.add(normalized)
        page._set_job_state(normalized, "running", progress=0)

    return _launch


def _drain_one_whisper_job(page, *, success: bool = True) -> str:
    """让最早的那个假 job 结束，并走完 ``_finish_job`` 的排空逻辑。"""

    proc, job = next(iter(page._jobs.items()))
    del page._jobs[proc]
    page._finished_count += 1
    if success:
        page._successful_outputs.append(f"{job['input']}.srt")
        page._set_job_state(job["input"], "done", progress=100)
    page._finish_job()
    return job["input"]


def test_whisper_stop_flag_resets_once_the_stopped_batch_drains(
    qtbot, monkeypatch, tmp_path
):
    """外部生产者挂住会话时，「停止」过的 ``_stop_requested`` 必须在排空处复位。

    此前唯一的复位点是 ``_start`` 的全量重置分支。在线视频页开着「下载并立即转录」时
    ``_maybe_emit_producer_closed`` 被 ``_external_producers`` 挡住，会话保持 active，
    那条分支再也走不到，于是标志永久为真：后续文件仍开跑但 ``batch_finished`` 不再发出、
    槽位占满后的文件永久卡在 ``_pending_inputs``、三个设置子页锁死，不重启无法恢复。
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_force_kill_remaining", lambda: None)
    launched: list[str] = []
    monkeypatch.setattr(page, "_launch_job", _fake_whisper_launcher(page, launched))
    page.parallel_spin.setValue(1)
    page._max_parallel_jobs = 1
    media = []
    for name in ("a.wav", "b.wav", "c.wav"):
        path = tmp_path / name
        path.write_bytes(b"RIFF")
        media.append(os.path.abspath(str(path)))

    page.set_external_producer_active("online-video", True)
    assert page.import_and_transcribe_media(media[0]) is True
    assert launched == [media[0]]

    page._stop()
    assert page._stop_requested is True

    # 被停掉的任务没有产物。
    _drain_one_whisper_job(page, success=False)

    # 生产者仍开着，会话不关闭；但这一批已经停完，标志必须复位。
    assert page._transcription_session_active is True
    assert page._stop_requested is False
    assert page.status_label.text().startswith("已停止")
    assert page.start_btn.isEnabled() is True
    assert page.stop_btn.isEnabled() is False
    assert page._subpages["settings"].isEnabled() is True
    assert page._subpages["quality"].isEnabled() is True
    assert page._subpages["advanced"].isEnabled() is True
    assert page.save_btn.isEnabled() is True

    batches: list[list[str]] = []
    page.batch_finished.connect(batches.append)

    # 生产者继续投喂：并行上限是 1，所以 c 必须排在 b 后面并在 b 结束时启动。
    assert page.import_and_transcribe_media(media[1]) is True
    assert page.import_and_transcribe_media(media[2]) is True
    assert launched == [media[0], media[1]]
    assert list(page._pending_inputs) == [media[2]]

    _drain_one_whisper_job(page)
    assert launched == [media[0], media[1], media[2]]
    assert batches == []

    _drain_one_whisper_job(page)
    assert not page._jobs and not page._pending_inputs
    # 排空后必须发出 batch_finished，否则这些 SRT 永远进不了自动翻译队列。
    assert batches == [[f"{media[1]}.srt", f"{media[2]}.srt"]]
    assert page.status_label.text().startswith("已完成")


def test_whisper_refuses_to_append_into_a_batch_that_is_still_stopping(
    qtbot, monkeypatch, tmp_path
):
    """停止落地之前追加的文件既启动不了也停不掉，必须当场拒绝而不是静默入队。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_force_kill_remaining", lambda: None)
    launched: list[str] = []
    monkeypatch.setattr(page, "_launch_job", _fake_whisper_launcher(page, launched))
    page.parallel_spin.setValue(1)
    page._max_parallel_jobs = 1
    media = []
    for name in ("a.wav", "b.wav", "c.wav"):
        path = tmp_path / name
        path.write_bytes(b"RIFF")
        media.append(os.path.abspath(str(path)))

    page.set_external_producer_active("online-video", True)
    assert page.import_and_transcribe_media(media[0]) is True

    page._stop()
    assert page._stop_requested is True

    assert page.import_and_transcribe_media(media[1]) is False
    assert list(page._pending_inputs) == []
    assert launched == [media[0]]
    # 文件仍留在输入列表里，用户可以在这一批停完后自己重新开始。
    listed = {
        page.input_list.item(index).data(Qt.UserRole)
        for index in range(page.input_list.count())
    }
    assert media[1] in listed
    assert any("正在停止当前转录批次" in line for line in page._merged_log)

    # 正向对照：停止落地之后同一个生产者的下一个文件照旧被接受并立刻开跑。
    _drain_one_whisper_job(page)
    assert page.import_and_transcribe_media(media[2]) is True
    assert launched == [media[0], media[2]]


def test_whisper_watched_folder_does_not_enqueue_while_a_stop_is_in_flight(
    qtbot, monkeypatch, tmp_path
):
    """自动导入路径同样不能把新发现的文件塞进一个正在停止的会话。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    launched: list[str] = []
    monkeypatch.setattr(page, "_launch_job", _fake_whisper_launcher(page, launched))
    first = tmp_path / "watched-1.wav"
    first.write_bytes(b"RIFF")
    second = tmp_path / "watched-2.wav"
    second.write_bytes(b"RIFF")
    page._transcription_session_active = True
    page._stop_requested = True

    page._apply_discovered([str(first)])

    assert list(page._pending_inputs) == []
    assert launched == []

    # 正向对照：停止标志复位后，同一个会话里新发现的文件照旧入队并启动。
    page._stop_requested = False
    page._apply_discovered([str(second)])

    assert launched == [os.path.abspath(str(second))]


def test_whisper_stop_shuts_the_watcher_down_instead_of_faking_it(
    qtbot, monkeypatch, tmp_path
):
    """``_stop`` closed the producer, which made every later scan a no-op.

    The timer kept firing and returning immediately, so files that landed after
    停止 were never discovered, while the button still read 停止监听.
    """
    page = _monitor_test_page(monkeypatch)
    qtbot.addWidget(page, before_close_func=lambda widget: widget.shutdown())
    page.auto_import_edit.setText(str(tmp_path))
    page.auto_trigger_combo.setCurrentIndex(2)
    page._start_monitor()
    assert page._scan_timer.isActive()
    page._pending_inputs.append(str(tmp_path / "queued.wav"))

    page._stop()

    assert page._auto_import_enabled is False
    assert page._scan_timer.isActive() is False
    assert page.auto_monitor_btn.text() == "开启监听"
    assert page.auto_status_label.text() == "监听未启动"


def test_whisper_finished_job_logs_are_released_in_a_long_session(qtbot):
    """Every job kept a 4000-line buffer alive for the page's whole lifetime."""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    total = _MAX_RETAINED_JOB_LOGS + 5

    for index in range(total):
        path = os.path.abspath(f"D:/watched/clip-{index}.wav")
        page._append_log("transcribed", prefix=f"[clip-{index}] ", job={"input": path})
        page._set_job_state(path, "done")

    holders = [view for view in page._job_views.values() if view["log"]]
    assert len(page._job_views) == total
    assert len(holders) <= _MAX_RETAINED_JOB_LOGS
    assert any(view.get("log_released") for view in page._job_views.values())
    # The newest job keeps its text; only the oldest ones give theirs back.
    newest = page._job_views[os.path.abspath(f"D:/watched/clip-{total - 1}.wav")]
    assert list(newest["log"]) == ["transcribed"]


def test_whisper_released_log_view_says_so(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = os.path.abspath("D:/watched/released.wav")
    page._add_input_paths([path], probe_metadata=False)
    page._append_log("old line", job={"input": path})
    page._set_job_state(path, "done")
    page._job_views[path]["log"].clear()
    page._job_views[path]["log_released"] = True

    page.input_list.setCurrentRow(0)

    assert "日志已回收" in page.log_area.toPlainText()


def test_whisper_running_job_log_survives_pruning(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    live = os.path.abspath("D:/watched/live.wav")
    page._append_log("still going", job={"input": live})
    page._set_job_state(live, "running", progress=10)

    for index in range(_MAX_RETAINED_JOB_LOGS + 5):
        path = os.path.abspath(f"D:/watched/done-{index}.wav")
        page._append_log("done", job={"input": path})
        page._set_job_state(path, "done")

    assert list(page._job_views[live]["log"]) == ["still going"]
    assert not page._job_views[live].get("log_released")


def test_whisper_log_area_never_outgrows_the_merged_buffer(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    cap = page._merged_log.maxlen

    for index in range(cap + 50):
        page._append_log(f"bulk {index}")

    assert page.log_area.document().blockCount() <= cap
    assert len(page._merged_log) == cap


def test_whisper_scoped_view_is_capped_to_the_task_buffer(qtbot, tmp_path):
    """The widget cap must follow the scope, not stay at the merged limit.

    A scoped view backed by a 4000-line deque holding up to 8000 lines on
    screen loses the surplus for good on the next re-render.
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "long.wav"
    page._add_input_paths([str(media)], probe_metadata=False)
    page.input_list.setCurrentRow(0)
    # A row that never ran has no view entry yet; the first logged line makes it.
    page._append_log("scoped start", prefix="[long.wav] ", job={"input": str(media)})
    job_cap = page._job_views[os.path.abspath(str(media))]["log"].maxlen

    for index in range(job_cap + 50):
        page._append_log(f"scoped {index}", prefix="[long.wav] ", job={"input": str(media)})

    assert page.log_area.document().blockCount() <= job_cap
    rendered_before = page.log_area.toPlainText()
    page._render_log_view()
    assert page.log_area.toPlainText() == rendered_before


def test_whisper_removing_many_rows_renders_the_log_once(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = [tmp_path / f"clip{index}.wav" for index in range(5)]
    page._add_input_paths([str(path) for path in media], probe_metadata=False)
    page.input_list.setCurrentRow(0)

    renders = []
    original = page._render_log_view
    page._render_log_view = lambda: (renders.append(1), original())[1]
    page.input_list.selectAll()
    page._remove_selected_inputs()

    assert page.input_list.count() == 0
    assert page._log_scope is None
    assert len(renders) == 1


def test_whisper_removing_rows_keeps_the_scoped_row_highlighted(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    scoped = tmp_path / "scoped.wav"
    page._add_input_paths(
        [str(scoped)] + [str(tmp_path / f"other{index}.wav") for index in range(3)],
        probe_metadata=False,
    )
    page.input_list.setCurrentRow(0)

    page.input_list.clearSelection()
    for row in (1, 2):
        page.input_list.item(row).setSelected(True)
    page._remove_selected_inputs()

    assert page._log_scope == os.path.abspath(str(scoped))
    assert page.input_list.currentItem() is page.input_list.item(0)


def test_whisper_remove_selected_inputs_without_selection_reports_why(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._add_input_paths([str(tmp_path / "only.wav")], probe_metadata=False)
    page.input_list.setCurrentRow(0)
    page.show_all_logs_btn.click()

    page._remove_selected_inputs()

    assert page.input_list.count() == 1
    assert "请先在列表中选择要移除的文件" in page.log_area.toPlainText()


def _shown_log_editor(qtbot) -> QTextEdit:
    """A *shown* editor: an unshown QTextEdit never populates its scroll range.

    Without this the scroll assertions below read ``max == val == 0`` and pass
    no matter what the follow logic does.
    """
    editor = QTextEdit()
    qtbot.addWidget(editor)
    editor.resize(400, 200)
    editor.show()
    qtbot.waitExposed(editor)
    return editor


@pytest.mark.serial
def test_append_ansi_lines_follows_the_tail_only_when_already_at_bottom(qtbot):
    editor = _shown_log_editor(qtbot)
    append_ansi_lines(editor, [f"line {index}" for index in range(200)])
    scroll_bar = editor.verticalScrollBar()
    assert scroll_bar.maximum() > 0
    assert scroll_bar.maximum() - scroll_bar.value() <= max(scroll_bar.singleStep(), 4)

    scroll_bar.setValue(0)
    append_ansi_lines(editor, ["arrived while reading the top"])
    assert scroll_bar.value() == 0

    scroll_bar.setValue(scroll_bar.maximum())
    append_ansi_lines(editor, ["arrived while at the tail"])
    assert scroll_bar.maximum() - scroll_bar.value() <= max(scroll_bar.singleStep(), 4)


@pytest.mark.serial
def test_append_ansi_lines_keeps_following_after_a_viewport_rewrap(qtbot):
    """Narrowing the viewport re-wraps long lines and grows ``maximum``.

    ``value`` stays put, so a pure distance test would read "user scrolled
    away" and the view would never follow the tail again.
    """
    editor = _shown_log_editor(qtbot)
    append_ansi_lines(editor, [f"wrap me {'x' * 300} {index}" for index in range(60)])
    scroll_bar = editor.verticalScrollBar()
    before = scroll_bar.maximum()

    editor.resize(160, 200)
    qtbot.waitUntil(lambda: scroll_bar.maximum() > before, timeout=3000)
    append_ansi_lines(editor, ["arrived after the rewrap"])

    assert scroll_bar.maximum() - scroll_bar.value() <= max(scroll_bar.singleStep(), 4)


def test_append_ansi_lines_tolerates_out_of_range_sgr_parameters(qtbot):
    """A huge parameter used to reach ``QColor`` and raise OverflowError."""
    editor = QTextEdit()
    qtbot.addWidget(editor)

    append_ansi_lines(editor, ["\x1b[38;2;99999999999999999999;0;0mhuge\x1b[0m"])

    assert editor.toPlainText().splitlines() == ["huge"]


def test_append_ansi_lines_paints_background_colors_on_the_background(qtbot):
    """``48;5;N`` used to fall into the ``38`` branch and repaint the text."""
    editor = QTextEdit()
    qtbot.addWidget(editor)

    append_ansi_lines(editor, ["\x1b[48;5;71mgreen bg\x1b[0m"])

    cursor = editor.textCursor()
    cursor.setPosition(1)
    char_format = cursor.charFormat()
    assert char_format.background().color().name() == "#5faf5f"
    assert char_format.foreground().color().name() != "#5faf5f"
    assert editor.toPlainText() == "green bg"


def test_append_ansi_lines_paints_simple_background_codes(qtbot):
    editor = QTextEdit()
    qtbot.addWidget(editor)

    append_ansi_lines(editor, ["\x1b[41mred bg\x1b[49mplain"])

    cursor = editor.textCursor()
    cursor.setPosition(1)
    assert cursor.charFormat().background().color().name() == "#cd3131"
    cursor.setPosition(len("red bg") + 1)
    assert cursor.charFormat().background().style() == Qt.BrushStyle.NoBrush
    assert editor.toPlainText() == "red bgplain"


def test_append_ansi_lines_swallows_signed_sgr_parameters(qtbot):
    """A ``-``/``+`` parameter byte used to fail the match and print raw ESC."""
    editor = QTextEdit()
    qtbot.addWidget(editor)

    append_ansi_lines(editor, ["before \x1b[38;2;-1;0;0mafter"])

    assert editor.toPlainText() == "before after"
    assert "\x1b" not in editor.toPlainText()


def test_append_ansi_lines_preserves_the_user_selection(qtbot):
    editor = QTextEdit()
    qtbot.addWidget(editor)
    append_ansi_lines(editor, ["first line", "second line"])
    cursor = editor.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(5, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    selected = editor.textCursor().selectedText()

    append_ansi_lines(editor, ["third line"])

    assert selected == "first"
    assert editor.textCursor().selectedText() == selected


def test_append_ansi_lines_tolerates_unmodelled_sgr_parameters(qtbot):
    """A colon-form or private SGR sequence must not abort the render.

    The escape regex accepts the whole private parameter range, so ``int()``
    used to raise straight out of a Qt slot -- qFatal + abort under PyQt5.
    """
    editor = QTextEdit()
    qtbot.addWidget(editor)

    append_ansi_lines(editor, ["\x1b[38:2::255:0:0mcolon form\x1b[0m", "\x1b[?1mprivate\x1b[0m"])

    assert "\x1b" not in editor.toPlainText()
    assert editor.toPlainText().splitlines() == ["colon form", "private"]


def test_main_log_renders_ansi_colors(translation_workspace):
    translation_workspace._log("[whisper-cli:out] \x1b[38;5;71mThis\x1b[0m")

    assert "\x1b" not in translation_workspace.workspace_page.log_text.toPlainText()
    assert "[whisper-cli:out] This" in translation_workspace.workspace_page.log_text.toPlainText()
    assert "#5faf5f" in translation_workspace.workspace_page.log_text.document().toHtml().lower()


def test_whisper_automation_defaults_on_for_legacy_settings(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.auto_translate_results_check.setChecked(True)

    page.apply_settings({"auto_import": {"folder": "D:/watch"}})

    assert page.auto_translate_results_check.isChecked() is True


def test_whisper_page_serializes_advanced_settings(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    expected_vad = set(DEFAULT_VAD) - {"enabled", "threshold", "model"}
    expected_cli = set(DEFAULT_WHISPER_CLI) - {
        "model", "language", "translate", "output_format", "print_progress",
        "output_csv", "output_json", "output_json_full",
    }
    assert set(page._advanced_vad_widgets) == expected_vad
    assert set(page._advanced_cli_widgets) == expected_cli

    page.apply_settings({
        "vad": {
            "min_speech_duration_ms": 450,
            "max_speech_duration_s": 12.5,
        },
        "whisper_cli": {
            "threads": 12,
            "temperature": 0.7,
            "debug_mode": True,
            "prompt": "Names: Ada, Grace",
            "future_option": "preserve",
        },
    })

    data = page.serialize_settings()

    assert data["vad"]["min_speech_duration_ms"] == 450
    assert data["vad"]["max_speech_duration_s"] == 12.5
    assert data["whisper_cli"]["threads"] == 12
    assert data["whisper_cli"]["temperature"] == 0.7
    assert data["whisper_cli"]["debug_mode"] is True
    assert data["whisper_cli"]["prompt"] == "Names: Ada, Grace"
    assert data["whisper_cli"]["future_option"] == "preserve"


def test_whisper_vad_duration_allows_explicit_values_above_five(qtbot):
    assert DEFAULT_VAD["max_speech_duration_s"] != 12.5
    assert load_params({
        "whisper_transcribe": {"vad": {"max_speech_duration_s": 12.5}}
    })["vad"]["max_speech_duration_s"] == 12.5

    parsed = build_parser().parse_args([
        "--input", "sample.wav", "--vad-max-speech-duration-s", "12.5",
    ])
    assert parsed.vad_max_speech_duration_s == 12.5

    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    duration = page._advanced_vad_widgets["max_speech_duration_s"]
    assert duration.maximum() > 5.0
    page.apply_settings({"vad": {"max_speech_duration_s": 12.5}})
    assert page.serialize_settings()["vad"]["max_speech_duration_s"] == 12.5


def test_whisper_page_uses_hardcoded_advanced_defaults(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    data = page.serialize_settings()

    for key, value in DEFAULT_VAD.items():
        assert data["vad"][key] == value
    for key, value in DEFAULT_WHISPER_CLI.items():
        assert data["whisper_cli"][key] == value
    assert data["whisper_cli"]["prompt"] == DEFAULT_WHISPER_CLI["prompt"]
    assert data["vad"]["min_speech_duration_ms"] == 300
    assert data["vad"]["min_silence_duration_ms"] == 300
    assert data["vad"]["speech_pad_ms"] == 100
    assert data["vad"]["samples_overlap"] == 0.21
    assert data["whisper_cli"]["max_context"] == 64
    assert data["whisper_cli"]["max_len"] == 74
    assert data["whisper_cli"]["print_confidence"] is False
    assert data["whisper_cli"]["prompt"] == ""


def test_whisper_page_restores_hardcoded_advanced_defaults(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    custom = page.serialize_settings()
    custom["vad"] = dict(custom["vad"])
    custom["whisper_cli"] = dict(custom["whisper_cli"])
    custom["srt_postprocess"] = dict(custom["srt_postprocess"])
    custom["timestamp_repair"] = dict(custom["timestamp_repair"])
    custom.update({
        "output": "D:/custom-output",
    })
    custom["vad"].update({
        "min_speech_duration_ms": 450,
        "min_silence_duration_ms": 650,
        "max_speech_duration_s": 12.5,
        "speech_pad_ms": 150,
        "samples_overlap": 0.35,
        "threshold": 0.42,
    })
    custom["whisper_cli"].update({
        "model": "D:/models/custom.ggml",
        "language": "French",
        "print_progress": False,
        "threads": 12,
        "max_context": -1,
        "max_len": 123,
        "temperature": 0.7,
        "debug_mode": True,
        "print_confidence": True,
        "prompt": "Names: Ada, Grace",
    })
    custom["srt_postprocess"]["remove_trailing_period"] = True
    custom["timestamp_repair"]["enabled"] = False
    page.apply_settings(custom)

    before_reset = page.serialize_settings()
    assert before_reset["vad"]["min_speech_duration_ms"] == 450
    assert before_reset["vad"]["min_silence_duration_ms"] == 650
    assert before_reset["vad"]["max_speech_duration_s"] == 12.5
    assert before_reset["vad"]["speech_pad_ms"] == 150
    assert before_reset["vad"]["samples_overlap"] == 0.35
    assert before_reset["whisper_cli"]["max_context"] == -1
    assert before_reset["whisper_cli"]["max_len"] == 123
    assert before_reset["whisper_cli"]["print_confidence"] is True
    assert before_reset["whisper_cli"]["prompt"] == "Names: Ada, Grace"
    non_advanced_before = {
        "output": before_reset["output"],
        "model": before_reset["whisper_cli"]["model"],
        "language": before_reset["whisper_cli"]["language"],
        "print_progress": before_reset["whisper_cli"]["print_progress"],
        "vad_threshold": before_reset["vad"]["threshold"],
        "srt_postprocess": before_reset["srt_postprocess"],
        "timestamp_repair": before_reset["timestamp_repair"],
    }

    page.advanced_reset_btn.click()
    data = page.serialize_settings()

    assert data["vad"]["min_speech_duration_ms"] == 300
    assert data["vad"]["min_silence_duration_ms"] == 300
    assert data["vad"]["speech_pad_ms"] == 100
    assert data["vad"]["samples_overlap"] == 0.21
    assert data["vad"]["max_speech_duration_s"] == DEFAULT_VAD["max_speech_duration_s"]
    assert data["whisper_cli"]["threads"] == 4
    assert data["whisper_cli"]["max_context"] == 64
    assert data["whisper_cli"]["max_len"] == 74
    assert data["whisper_cli"]["temperature"] == 0.0
    assert data["whisper_cli"]["debug_mode"] is False
    assert data["whisper_cli"]["print_confidence"] is False
    assert data["whisper_cli"]["prompt"] == ""
    non_advanced_after = {
        "output": data["output"],
        "model": data["whisper_cli"]["model"],
        "language": data["whisper_cli"]["language"],
        "print_progress": data["whisper_cli"]["print_progress"],
        "vad_threshold": data["vad"]["threshold"],
        "srt_postprocess": data["srt_postprocess"],
        "timestamp_repair": data["timestamp_repair"],
    }
    assert non_advanced_after == non_advanced_before


def test_whisper_monitor_starts_only_newly_discovered_files(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._add_input_paths(
        ["D:/watched/already-completed.wav"], probe_metadata=False
    )
    started_paths = []
    monkeypatch.setattr(page, "_start", lambda paths=None: started_paths.append(paths))

    page._apply_discovered(["D:/watched/new-file.wav"])

    assert started_paths == [[os.path.abspath("D:/watched/new-file.wav")]]


def test_whisper_monitor_initial_scan_baseline(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    (tmp_path / "old.wav").write_bytes(b"RIFF")
    (tmp_path / "new.wav").write_bytes(b"RIFF")
    started_paths = []
    monkeypatch.setattr(page, "_start", lambda paths=None: started_paths.append(paths))

    page._monitor_snapshot.add(str(tmp_path / "old.wav"))
    page._apply_discovered([str(tmp_path / "new.wav")])

    assert started_paths == [[str(tmp_path / "new.wav")]]


def test_whisper_monitor_stable_check_requires_three_stable_seconds(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "stable.wav"
    path.write_bytes(b"RIFF")
    monkeypatch.setattr(page, "_is_media_readable", lambda _path: True)
    page._pending_monitor_files[str(path)] = (4, path.stat().st_mtime_ns, 100.0, 0, 0.0)

    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 102.99)
    assert page._check_pending_monitor_files() == []
    assert str(path) in page._pending_monitor_files

    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 103.0)
    assert page._check_pending_monitor_files() == [str(path)]
    assert str(path) not in page._pending_monitor_files


def test_whisper_monitor_growth_resets_stability_time(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "growing.wav"
    path.write_bytes(b"RIFF")
    old_mtime = path.stat().st_mtime_ns
    page._pending_monitor_files[str(path)] = (4, old_mtime, 100.0, 0, 0.0)
    path.write_bytes(b"RIFF-more")

    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 102.0)
    assert page._check_pending_monitor_files() == []
    state = page._pending_monitor_files[str(path)]
    assert state[0] == 9
    assert state[2] == 102.0


def test_whisper_monitor_removes_deleted_pending_file(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "deleted.wav"
    page._pending_monitor_files[str(path)] = (4, 0, 100.0, 0, 0.0)

    assert page._check_pending_monitor_files() == []
    assert str(path) not in page._pending_monitor_files


def test_whisper_monitor_same_size_mtime_change_resets_stability(
    qtbot, monkeypatch, tmp_path
):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "rewritten.wav"
    path.write_bytes(b"RIFF")
    old_mtime = path.stat().st_mtime_ns
    page._pending_monitor_files[str(path)] = (4, old_mtime, 100.0, 0, 0.0)
    os.utime(path, ns=(old_mtime + 1_000_000, old_mtime + 1_000_000))

    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 104.0)

    assert page._check_pending_monitor_files() == []
    assert page._pending_monitor_files[str(path)][2] == 104.0


def test_whisper_monitor_never_transcribes_empty_file(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "empty.wav"
    path.write_bytes(b"")
    page._pending_monitor_files[str(path)] = (
        0, path.stat().st_mtime_ns, 100.0, 0, 0.0
    )
    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 200.0)

    assert page._check_pending_monitor_files() == []
    assert str(path) in page._pending_monitor_files


def test_failed_watched_input_is_requeued_with_limited_backoff(
    qtbot, monkeypatch, tmp_path
):
    page = _monitor_test_page(monkeypatch)
    qtbot.addWidget(page, before_close_func=lambda widget: widget.shutdown())
    path = tmp_path / "partial.wav"
    path.write_bytes(b"RIFF")
    normalized = str(path.resolve())
    page._auto_import_enabled = True
    page._monitor_snapshot.add(normalized)
    fake = _make_finished_fake_process(exit_code=2)
    page._jobs[fake] = {
        "input": normalized,
        "stdout_buf": [],
        "started_at": 0.0,
        "prefix": "[partial.wav] ",
        "watched": True,
        "monitor_retry_count": 0,
    }
    monkeypatch.setattr(page, "sender", lambda: fake)

    page._on_finished()

    assert normalized not in page._monitor_snapshot
    assert normalized in page._pending_monitor_files
    assert page._pending_monitor_files[normalized][3] == 1
    assert page._watcher_debounce_timer.isActive()
    assert not page._jobs
    assert not page._metadata_probe_workers


@pytest.mark.serial
def test_whisper_shutdown_waits_for_metadata_threads(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    class SlowProbe(QThread):
        def run(self):
            started.set()
            release.wait(2)

    started = threading.Event()
    release = threading.Event()
    worker = SlowProbe(page)
    page._metadata_probe_workers.add(worker)
    worker.start()
    assert started.wait(1)

    release_timer = threading.Timer(0.05, release.set)
    release_timer.start()
    try:
        page.shutdown()
    finally:
        release.set()
        release_timer.join(timeout=1)

    assert not worker.isRunning()


def test_whisper_force_cleanup_removes_only_matching_job_artifacts(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    # 真实形状的 token（uuid4().hex）：旧用例用的 `job-token-*` 含非 hex 字符，
    # 恰好躲过了清扫器的文件名正则——那是运气，不是隔离。
    token = uuid.uuid4().hex
    input_path = tmp_path / "audio.wav"
    input_path.write_bytes(b"RIFF")
    from whisper_transcribe.config import stop_flag_path

    stop_marker = Path(stop_flag_path(str(input_path), token))
    stop_marker.write_text("", encoding="utf-8")
    lock_path = tmp_path / "audio.srt.whisper.lock"
    lock_path.write_text(
        json.dumps({"pid": os.getpid(), "job_id": token}), encoding="utf-8"
    )
    # 暂存目录由 conftest 重定向到本用例的 tmp_path：共享 %TEMP% 里另一个 worker
    # 的 WhisperTranscribePage 每构造一次就扫同一个目录并 unlink。
    scratch = whisper_page_module.scratch_root()
    temporary = scratch / f"whisper_in_{token}_{os.getpid()}_leftover.wav"
    temporary.write_bytes(b"RIFF")
    other = scratch / f"whisper_in_{uuid.uuid4().hex}_{os.getpid()}_leftover.wav"
    other.write_bytes(b"RIFF")

    page._cleanup_job_runtime_artifacts({
        "input": str(input_path),
        "job_token": token,
        "output_dir": str(tmp_path),
    })

    assert not stop_marker.exists()
    assert not lock_path.exists()
    assert not temporary.exists()
    assert other.exists()


def test_whisper_scratch_files_never_land_in_the_shared_temp_dir(qtbot, tmp_path):
    """暂存目录必须是被重定向过的沙箱，不能是共享 `%TEMP%`。

    页面构造本身就会清扫这个目录（`_sweep_orphan_temp_artifacts`），指到真实
    `%TEMP%` 时会删掉开发者机器上真实的转录残留，并行 lane 里还会跨 worker 互删。
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    root = whisper_page_module.scratch_root()

    assert root != Path(tempfile.gettempdir())
    assert root.parent == tmp_path, "每条用例必须有自己的 scratch 根，不能只做到每进程共享"
    assert root.is_dir()


def test_whisper_shutdown_force_kills_even_when_a_graceful_stop_is_pending(
    qtbot, tmp_path, monkeypatch
):
    """Closing the app must not be swallowed by an in-flight 3-second stop grace.

    The grace timer never fires once the process is gone, so returning early left
    the whisper-cli tree running and its scratch WAV on disk.
    """
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    token = uuid.uuid4().hex
    input_path = tmp_path / "audio.wav"
    input_path.write_bytes(b"RIFF")
    # Owned by this very process, so the startup sweep would deliberately keep
    # it -- only the force-kill cleanup can be what removes it here.
    temporary = (
        whisper_page_module.scratch_root()
        / f"whisper_in_{token}_{os.getpid()}_scratch.wav"
    )
    temporary.write_bytes(b"RIFF")
    # `_stop()` 会武装一个 3 秒的 `QTimer.singleShot(3000, self._force_kill_remaining)`。
    # 用例同步断言完就结束，定时器仍然武装着，回调落在后面某条毫不相干的用例里——
    # 目前不出事只因为 `_jobs` 已清空让循环体空转，是巧合而非设计。这里拦住
    # singleShot 本身，既验证优雅停止确实请求了 3 秒宽限，又不把真实回调遗留给后续用例。
    scheduled_grace = []
    monkeypatch.setattr(
        whisper_page_module.QTimer,
        "singleShot",
        staticmethod(lambda delay, callback: scheduled_grace.append((delay, callback))),
    )
    proc = QProcess(page)
    page._jobs[proc] = {
        "input": str(input_path),
        "job_token": token,
        "output_dir": str(tmp_path),
        "params_file": "",
        "prefix": "[audio.wav] ",
        "stop_requested": False,
    }
    try:
        page._stop()
        assert page._stop_requested is True
        assert temporary.exists(), "a graceful stop leaves cleanup to the grace timer"
        assert len(scheduled_grace) == 1 and scheduled_grace[0][0] == 3000

        page.shutdown()

        assert not temporary.exists()
        # 收尾必须由 shutdown 自己完成，不能是宽限定时器替它做的。
        assert len(scheduled_grace) == 1
    finally:
        page._jobs.clear()


def test_whisper_cleanup_survives_a_locked_temporary_file(qtbot, tmp_path, monkeypatch):
    """A PermissionError from one unlink must not abort the rest of the cleanup."""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    token = uuid.uuid4().hex
    params_file = tmp_path / "params.json"
    params_file.write_text("{}", encoding="utf-8")
    locked = (
        whisper_page_module.scratch_root()
        / f"whisper_in_{token}_{os.getpid()}_lock.wav"
    )
    locked.write_bytes(b"RIFF")

    original = Path.unlink

    def flaky_unlink(self, missing_ok=False):
        if self == locked:
            raise PermissionError("file in use")
        return original(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", flaky_unlink)
        page._cleanup_job_runtime_artifacts({
            "input": "",
            "job_token": token,
            "output_dir": str(tmp_path),
            "params_file": str(params_file),
        })

        assert not params_file.exists()
    locked.unlink(missing_ok=True)


def test_whisper_monitor_waits_for_stable_file_before_starting(qtbot, monkeypatch, tmp_path):
    page = _monitor_test_page(monkeypatch)
    qtbot.addWidget(page, before_close_func=lambda widget: widget.shutdown())
    path = tmp_path / "new.wav"
    path.write_bytes(b"RIFF")
    monkeypatch.setattr(page, "_is_media_readable", lambda _path: True)
    page.auto_import_edit.setText(str(tmp_path))
    discovered = []
    monkeypatch.setattr(
        page, "_apply_discovered", lambda paths, initial=False: discovered.append(paths)
    )

    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 100.0)
    page._on_scan_tick()

    normalized = os.path.abspath(str(path))
    assert discovered == []
    assert normalized in page._pending_monitor_files

    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 103.0)
    page._on_scan_tick()

    assert discovered == [[normalized]]
    assert page._watcher_debounce_timer.isActive()
    assert not page._jobs
    assert not page._metadata_probe_workers


def test_whisper_monitor_shutdown_blocks_a_late_pending_file_callback(
    qtbot, monkeypatch, tmp_path
):
    """The pytest-qt close hook must stop monitor-owned work before teardown."""
    page = _monitor_test_page(monkeypatch)
    qtbot.addWidget(page, before_close_func=lambda widget: widget.shutdown())
    path = tmp_path / "pending.wav"
    path.write_bytes(b"RIFF")
    page.auto_import_edit.setText(str(tmp_path))
    monkeypatch.setattr("gui.pages.whisper_transcribe_page.time.time", lambda: 100.0)

    page._on_scan_tick()

    assert page._pending_monitor_files
    assert page._watcher_debounce_timer.isActive()

    page.shutdown()

    assert not page._scan_timer.isActive()
    assert not page._watcher_debounce_timer.isActive()
    assert not page._pending_monitor_files
    assert page._producer_close_requested is True
    assert page._producer_closed_emitted is True
    assert not page._jobs
    assert not page._metadata_probe_workers

    calls = []

    def forbidden(name):
        def fail(*_args, **_kwargs):
            calls.append(name)
            raise AssertionError(f"late callback reached {name}")

        return fail

    monkeypatch.setattr(page, "_scan_folder", forbidden("scan"))
    monkeypatch.setattr(page, "_resolve_ffprobe_path", forbidden("ffprobe"))
    monkeypatch.setattr(
        whisper_page_module,
        "load_online_video_settings",
        forbidden("settings-load"),
    )
    monkeypatch.setattr(page, "_persist_settings", forbidden("settings-save"))

    page._on_scan_tick()

    assert calls == []
    assert not page._watcher_debounce_timer.isActive()


def test_whisper_monitor_dual_mode_starts_periodic_scan(qtbot, monkeypatch, tmp_path):
    page = _monitor_test_page(monkeypatch)
    qtbot.addWidget(page, before_close_func=lambda widget: widget.shutdown())
    page.auto_import_edit.setText(str(tmp_path))
    page.auto_trigger_combo.setCurrentIndex(2)

    page._start_monitor()

    assert page._scan_timer.isActive()
    page._stop_monitor()


def test_whisper_finished_job_starts_c_while_b_is_still_running(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    running_b = QObject()
    page._max_parallel_jobs = 2
    page._jobs = {running_b: {}}
    page._pending_inputs = deque(["c.wav"])
    launched = []
    monkeypatch.setattr(page, "_launch_job", lambda path: launched.append(path))

    page._finish_job()

    assert running_b in page._jobs
    assert launched == ["c.wav"]
    assert not page._pending_inputs


def test_whisper_page_clears_pending_on_stop(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._pending_inputs = ["a.wav", "b.wav"]
    page._jobs = {}
    stopped = []
    page._append_log = lambda msg, prefix="", **_kwargs: stopped.append(msg)

    page._stop()

    assert page._stop_requested is True
    assert not page._pending_inputs
    assert any("终止" in msg for msg in stopped)


def test_whisper_page_error_occurred_emits_failure(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._finished_count = 0
    failures = []
    page._append_log = lambda msg, prefix="", **_kwargs: failures.append(msg)

    class FakeProcess(QObject):
        def __init__(self):
            super().__init__()

    fake = FakeProcess()
    page._jobs[fake] = {
        "input": "a.wav",
        "stdout_buf": [],
        "started_at": 0.0,
        "prefix": "[a.wav] ",
    }
    monkeypatch.setattr(page, "sender", lambda: fake)
    page._on_error_occurred(QProcess.ProcessError.FailedToStart)

    assert fake not in page._jobs
    assert any("进程启动失败" in msg for msg in failures)


def _make_finished_fake_process(stdout_remnant: bytes = b"", exit_code: int = 0):
    """Build a QObject that mimics the QProcess surface used by _on_finished."""
    from PyQt5.QtCore import QByteArray

    class FakeProcess(QObject):
        def __init__(self):
            super().__init__()
            self._stdout_remnant = stdout_remnant
            self._exit_code = exit_code

        def exitCode(self) -> int:
            return self._exit_code

        def readAllStandardOutput(self) -> QByteArray:
            return QByteArray(self._stdout_remnant)

        def deleteLater(self) -> None:  # noqa: N802 - mimic Qt API
            pass

    return FakeProcess()


def test_whisper_page_finished_with_stdout_path_succeeds(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._finished_count = 0
    page._total_count = 1
    input_path = tmp_path / "media" / "audio.wav"
    srt_path = tmp_path / "audio.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    logs = []
    page._append_log = lambda msg, prefix="", **_kwargs: logs.append(msg)
    finished = []
    discovered = []
    page.subtitle_source_discovered.connect(lambda *args: discovered.append(args))
    page.transcribe_finished.connect(
        lambda p: finished.append((p, tuple(discovered)))
    )

    fake = _make_finished_fake_process(stdout_remnant=b"", exit_code=0)
    page._jobs[fake] = {
        "input": str(input_path),
        "stdout_buf": [str(srt_path) + "\n"],
        "started_at": 0.0,
        "prefix": "[audio.wav] ",
    }
    monkeypatch.setattr(page, "sender", lambda: fake)
    page._on_finished()

    assert fake not in page._jobs
    link = (str(srt_path.resolve()), str(input_path), "")
    assert discovered == [link]
    assert finished == [(str(srt_path.resolve()), (link,))]
    assert any("[完成]" in msg and str(srt_path.resolve()) in msg for msg in logs)


def test_whisper_stop_racing_exit_zero_never_emits_success(qtbot, monkeypatch, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    input_path = tmp_path / "media" / "audio.wav"
    output = tmp_path / "audio.srt"
    output.write_text(_MINIMAL_SRT, encoding="utf-8")
    finished = []
    page.transcribe_finished.connect(finished.append)
    discovered = []
    page.subtitle_source_discovered.connect(lambda *args: discovered.append(args))
    fake = _make_finished_fake_process(exit_code=0)
    page._jobs[fake] = {
        "input": str(input_path),
        "stdout_buf": [str(output) + "\n"],
        "started_at": 0.0,
        "prefix": "[audio.wav] ",
        "stop_requested": True,
    }
    monkeypatch.setattr(page, "sender", lambda: fake)

    page._on_finished()

    assert finished == []
    assert discovered == []
    assert str(output.resolve()) not in page._successful_outputs


def test_whisper_process_error_and_finished_settle_job_only_once(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._total_count = 1
    fake = _make_finished_fake_process(exit_code=1)
    page._jobs[fake] = {
        "input": "audio.wav",
        "stdout_buf": [],
        "started_at": 0.0,
        "prefix": "[audio.wav] ",
    }
    settlements = []
    monkeypatch.setattr(page, "sender", lambda: fake)
    monkeypatch.setattr(page, "_finish_job", lambda: settlements.append(True))

    page._on_error_occurred(QProcess.ProcessError.FailedToStart)
    page._on_finished()

    assert page._finished_count == 1
    assert settlements == [True]


def test_whisper_crash_is_not_reported_as_start_failure(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    fake = _make_finished_fake_process(exit_code=1)
    page._jobs[fake] = {
        "input": "audio.wav",
        "stdout_buf": [],
        "started_at": 0.0,
        "prefix": "[audio.wav] ",
    }
    logs = []
    page._append_log = lambda msg, prefix="", **_kwargs: logs.append(msg)
    monkeypatch.setattr(page, "sender", lambda: fake)

    page._on_error_occurred(QProcess.ProcessError.Crashed)

    assert fake in page._jobs
    assert not any("启动失败" in message for message in logs)


def test_manual_whisper_batch_completion_closes_the_producer(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    closed = []
    page.producer_closed.connect(lambda: closed.append(True))
    page._auto_import_enabled = False

    page._finish_job()

    assert closed == [True]
    assert page._producer_closed_emitted is True


def test_online_video_producer_keeps_whisper_session_open_between_sub_batches(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    closed = []
    page.producer_closed.connect(lambda: closed.append(True))
    page._transcription_session_active = True
    page.set_external_producer_active("online-video", True)

    page._finish_job()

    assert closed == []
    assert page._transcription_session_active is True

    page.set_external_producer_active("online-video", False)

    assert closed == [True]
    assert page._transcription_session_active is False


def test_stopping_monitor_while_final_transcription_finishes_keeps_srt(
    qtbot, monkeypatch, tmp_path
):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    srt_path = tmp_path / "last.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    proc = _make_finished_fake_process(exit_code=0)
    page._jobs[proc] = {
        "input": str(tmp_path / "last.wav"),
        "stdout_buf": [str(srt_path) + "\n"],
        "started_at": 0.0,
        "prefix": "[last.wav] ",
    }
    page._total_count = 1
    page._auto_import_enabled = True
    lifecycle = []
    page.transcribe_finished.connect(lambda path: lifecycle.append(("srt", path)))
    page.producer_closed.connect(lambda: lifecycle.append(("closed", None)))
    monkeypatch.setattr(page, "sender", lambda: proc)

    page._stop_monitor(user_action=False)
    page._on_finished()

    assert lifecycle == [("srt", str(srt_path.resolve())), ("closed", None)]


def test_whisper_page_finished_stdout_empty_finds_file_on_disk(qtbot, monkeypatch, tmp_path):
    """stdout 为空（finished 抢先于 readyRead）时，靠磁盘回退找到输出，不报失败。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._finished_count = 0
    page._total_count = 1
    srt_path = tmp_path / "audio.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    import time as _time
    started_at = _time.time() - 1
    logs = []
    page._append_log = lambda msg, prefix="", **_kwargs: logs.append(msg)
    finished = []
    page.transcribe_finished.connect(lambda p: finished.append(p))

    fake = _make_finished_fake_process(stdout_remnant=b"", exit_code=0)
    page.output_edit.setText(str(tmp_path))
    page._jobs[fake] = {
        "input": str(tmp_path / "audio.wav"),
        "stdout_buf": [],
        "started_at": started_at,
        "prefix": "[audio.wav] ",
    }
    monkeypatch.setattr(page, "sender", lambda: fake)
    page._on_finished()

    assert fake not in page._jobs
    assert finished == [str(srt_path.resolve())]
    assert any("[完成]" in msg for msg in logs)
    assert not any("[失败]" in msg for msg in logs)


def test_whisper_page_finished_drains_remaining_stdout(qtbot, monkeypatch, tmp_path):
    """finished 时残留 stdout 被 readAllStandardOutput 排空并用于解析输出路径。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._finished_count = 0
    page._total_count = 1
    srt_path = tmp_path / "audio.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    logs = []
    page._append_log = lambda msg, prefix="", **_kwargs: logs.append(msg)
    finished = []
    page.transcribe_finished.connect(lambda p: finished.append(p))

    remnant = (str(srt_path) + "\n").encode("utf-8")
    fake = _make_finished_fake_process(stdout_remnant=remnant, exit_code=0)
    page._jobs[fake] = {
        "input": str(tmp_path / "audio.wav"),
        "stdout_buf": [],
        "started_at": 0.0,
        "prefix": "[audio.wav] ",
    }
    monkeypatch.setattr(page, "sender", lambda: fake)
    page._on_finished()

    assert fake not in page._jobs
    assert finished == [str(srt_path.resolve())]
    assert any("[完成]" in msg for msg in logs)


def test_whisper_page_finished_nonzero_exit_reports_failure(qtbot, monkeypatch):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page._finished_count = 0
    page._total_count = 1
    logs = []
    page._append_log = lambda msg, prefix="", **_kwargs: logs.append(msg)
    finished = []
    page.transcribe_finished.connect(lambda p: finished.append(p))

    fake = _make_finished_fake_process(stdout_remnant=b"", exit_code=2)
    page._jobs[fake] = {
        "input": "a.wav",
        "stdout_buf": [],
        "started_at": 0.0,
        "prefix": "[a.wav] ",
    }
    monkeypatch.setattr(page, "sender", lambda: fake)
    page._on_finished()

    assert fake not in page._jobs
    assert finished == []
    assert any("[失败] 退出码 2" in msg for msg in logs)


def test_whisper_page_resolve_output_supports_non_srt_format(qtbot, monkeypatch, tmp_path):
    """_resolve_existing_output 根据 output_format_combo 搜索对应扩展名。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.output_edit.setText(str(tmp_path))
    page.output_format_combo.setCurrentText("vtt")
    vtt_path = tmp_path / "audio.vtt"
    vtt_path.write_text("WEBVTT\n", encoding="utf-8")
    import time as _time
    started_at = _time.time() - 1

    resolved = page._resolve_existing_output("", str(tmp_path / "audio.wav"), started_at)
    assert resolved == str(vtt_path.resolve())


def test_whisper_page_resolve_output_json_full_uses_json_ext(qtbot, monkeypatch, tmp_path):
    """json-full 格式产生的文件扩展名是 .json。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.output_edit.setText(str(tmp_path))
    page.output_format_combo.setCurrentText("json-full")
    json_path = tmp_path / "audio.json"
    json_path.write_text("{}", encoding="utf-8")
    import time as _time
    started_at = _time.time() - 1

    resolved = page._resolve_existing_output("", str(tmp_path / "audio.wav"), started_at)
    assert resolved == str(json_path.resolve())


def test_whisper_output_resolver_uses_job_snapshot_and_requires_a_file(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    snapshot_dir = tmp_path / "snapshot"
    live_dir = tmp_path / "live"
    snapshot_dir.mkdir()
    live_dir.mkdir()
    expected = snapshot_dir / "audio.json"
    expected.write_text("{}", encoding="utf-8")
    started_at = time.time() - 1

    page.output_edit.setText(str(live_dir))
    page.output_format_combo.setCurrentText("srt")
    resolved = page._resolve_existing_output(
        str(snapshot_dir / "missing.json"),
        str(tmp_path / "audio.wav"),
        started_at,
        output_dir=str(snapshot_dir),
        fmt="json-full",
    )

    assert resolved == str(expected.resolve())
    expected.unlink()
    assert page._resolve_existing_output(
        str(snapshot_dir / "missing.json"),
        str(tmp_path / "audio.wav"),
        started_at,
        output_dir=str(snapshot_dir),
        fmt="json-full",
    ) == ""


def _online_subtitle(window, tmp_path, name: str = "online") -> str:
    """One landed online subtitle, with the online-video page's switch turned on."""
    window.online_video_page.settings = replace(
        window.online_video_page.settings, auto_translate_subtitles=True
    )
    srt_path = tmp_path / f"{name}.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    return str(srt_path)


@pytest.fixture
def delayed_workspace_restore_window(qtbot, monkeypatch, tmp_path):
    _isolate_ui_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "MainWindowTest")
    QSettings("SubForgeTest", "MainWindowTest").clear()
    callbacks = []
    monkeypatch.setattr(
        main_window_module.BiliUploadPage, "restore_video_session",
        lambda self, callback=None: callbacks.append(callback),
    )
    monkeypatch.setattr(
        controller_module.TranslationSessionManager, "restore_catalog_async",
        lambda self, callback=None: callback(None),
    )
    window = MainWindow()
    qtbot.addWidget(window, before_close_func=discard_unsaved_glossary_fixture)
    yield window, callbacks
    discard_unsaved_glossary_fixture(window)
    window.close()


@pytest.mark.serial
@pytest.mark.parametrize("origin", ["whisper", "online_subtitle"])
@pytest.mark.parametrize("change", ["none", "disable", "close_producer"])
def test_early_automatic_import_replays_after_workspace_restore(
    delayed_workspace_restore_window, monkeypatch, tmp_path, origin, change
):
    window, callbacks = delayed_workspace_restore_window
    path = _online_subtitle(window, tmp_path, "early")
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    window.translation_controller._whisper_producer_closed = False
    starts = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: starts.append(kwargs))
    assert len(callbacks) == 1
    assert window.translation_controller._workspace_restoring
    if origin == "whisper":
        window.translation_controller._on_whisper_transcribe_file_finished(path)
        window.translation_controller._on_whisper_transcribe_file_finished(path)
    else:
        handoff = SubtitleHandoff(path)
        window.translation_controller._on_online_subtitle_ready(handoff)
        assert handoff.accepted
        window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(path))
    document = window.translation_controller._document_manager.get(path)
    assert document is not None
    assert window.translation_controller._translation_session_manager.document_id_for_path(path) is None
    assert starts == []
    assert len(window.translation_controller._pending_automatic_imports) == 1
    if change == "disable":
        window.whisper_transcribe_page.auto_translate_results_check.setChecked(False)
        window.online_video_page.settings = replace(
            window.online_video_page.settings, auto_translate_subtitles=False
        )
    elif change == "close_producer":
        window.translation_controller._on_whisper_transcribe_producer_closed()
    # Restore completion must use the already parsed object and its new stable ID.
    monkeypatch.setattr(
        window.translation_controller._document_manager, "import_paths",
        lambda *_: pytest.fail("restore replay must not parse imported subtitles again"),
    )
    callbacks.pop()(None)
    assert window.translation_controller._document_manager.get(path) is document
    assert not window.translation_controller._workspace_restoring
    assert window.translation_controller._pending_automatic_imports == []
    if change == "disable":
        assert starts == []
    else:
        assert len(starts) == 1
        request = starts[0]["_request"]
        assert request.document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(path),)
        dynamic = origin == "whisper" and change != "close_producer"
        assert starts[0]["accept_dynamic_inputs"] is dynamic
        assert request.live_input_policy == ("producer" if dynamic else "frozen")
    assert window.translation_controller._batch_worker is None


@pytest.mark.serial
@pytest.mark.parametrize("origin", ["whisper", "online_subtitle"])
@pytest.mark.parametrize("discard", ["reimport", "paused"])
def test_early_automatic_import_does_not_resume_replaced_or_paused_document(
    delayed_workspace_restore_window, monkeypatch, tmp_path, origin, discard
):
    window, callbacks = delayed_workspace_restore_window
    path = _online_subtitle(window, tmp_path, "early-discarded")
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    starts = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: starts.append(kwargs))
    if origin == "whisper":
        window.translation_controller._on_whisper_transcribe_file_finished(path)
    else:
        window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(path))
    original = window.translation_controller._document_manager.get(path)
    if discard == "reimport":
        window.translation_controller._document_manager.remove_paths({path})
        window.translation_controller._import_subtitle_paths([path], origin="manual")
        assert window.translation_controller._document_manager.get(path) is not original
    else:
        manager = window.translation_controller._translation_session_manager
        list_views = manager.list_document_views
        monkeypatch.setattr(manager, "list_document_views", lambda *args, **kwargs: tuple(
            replace(view, status="paused") for view in list_views(*args, **kwargs)
        ))
    callbacks.pop()(None)
    assert starts == []
    assert window.translation_controller._pending_automatic_imports == []


def test_an_online_subtitle_starts_its_own_translation(
    translation_with_producers, monkeypatch, tmp_path
):
    """在线字幕跳过了转录，也就跳过了转录页那个自动翻译开关——它得有自己的。"""
    window = translation_with_producers
    srt_path = _online_subtitle(window, tmp_path)
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: calls.append(True)
    )

    window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(srt_path))

    assert calls == [True]


def test_an_online_subtitle_that_is_not_an_srt_is_reported_back_as_rejected(
    translation_with_producers, tmp_path
):
    """翻译页只认 SRT。拒收必须回执，否则在线视频页会去报「已加入翻译队列」（N-09）。"""
    window = translation_with_producers
    vtt_path = tmp_path / "raw.vtt"
    vtt_path.write_text("WEBVTT\n", encoding="utf-8")
    handoff = SubtitleHandoff(str(vtt_path))

    window.translation_controller._on_online_subtitle_ready(handoff)

    assert handoff.accepted is False
    assert "SRT" in handoff.note
    assert window.translation_controller._document_manager.paths() == []


def test_an_imported_online_subtitle_answers_the_handoff(translation_with_producers, tmp_path):
    """导入成功同样要回执：页面的「已加入翻译队列」只能由这一句授权。"""
    window = translation_with_producers
    srt_path = _online_subtitle(window, tmp_path, "answered")
    window.online_video_page.settings = replace(
        window.online_video_page.settings, auto_translate_subtitles=False
    )
    handoff = SubtitleHandoff(srt_path)

    window.translation_controller._on_online_subtitle_ready(handoff)

    assert handoff.accepted is True
    assert window.translation_controller._document_manager.paths()


def test_an_online_subtitle_respects_its_automation_switch(
    translation_with_producers, monkeypatch, tmp_path
):
    """关掉开关只该停掉自动翻译，导入仍然要发生。"""
    window = translation_with_producers
    srt_path = _online_subtitle(window, tmp_path)
    window.online_video_page.settings = replace(
        window.online_video_page.settings, auto_translate_subtitles=False
    )
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: calls.append(True)
    )

    window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(srt_path))

    assert calls == []
    assert window.translation_controller._document_manager.paths()


def test_an_online_subtitle_never_asks_to_retranslate_everything(
    translation_with_producers, monkeypatch, tmp_path
):
    """没有待译文件时开批会弹模态问「是否重新翻译全部」——那是用户没请求过的。"""
    window = translation_with_producers
    srt_path = _online_subtitle(window, tmp_path)
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: calls.append(kwargs["_request"])
    )

    window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(srt_path))

    assert len(calls) == 1
    assert calls[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(srt_path),)
    assert calls[0].action == "resume_missing"
    assert window.translation_controller._subtitle_batch_translate_pending is False


def test_an_online_subtitle_waits_for_a_running_translation(
    translation_with_producers, monkeypatch, tmp_path
):
    """下载队列在翻译进行中完成时，字幕排到下一批而不是被丢掉。"""
    window = translation_with_producers
    srt_path = _online_subtitle(window, tmp_path)

    class FinishedWorker:
        def isRunning(self):
            return False

    worker = FinishedWorker()
    task = window.translation_controller._translation_tasks.try_start("single", ["active.srt"], {"active.srt": 0})
    assert task is not None
    assert window.translation_controller._translation_tasks.attach_worker(task, worker)
    assert window.translation_controller._translation_tasks.mark_running(task)
    window.translation_controller._worker = worker
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: calls.append(True)
    )

    window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(srt_path))

    assert calls == []
    assert window.translation_controller._subtitle_batch_translate_pending is False
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(srt_path),)

    # 只有物理清理后才开始冻结的新字幕请求。
    window.translation_controller._on_translation_worker_finished(worker)

    assert calls == [True]
    assert window.translation_controller._subtitle_batch_translate_pending is False


def test_online_subtitle_defers_only_new_document_when_live_queue_rejects_it(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    srt_path = _online_subtitle(window, tmp_path, "restart-online")

    class RunningWorker:
        def __init__(self):
            self.stop_calls = 0

        def isRunning(self):
            return True

        def request_stop(self):
            self.stop_calls += 1

    worker = RunningWorker()
    task = window.translation_controller._translation_tasks.try_start("batch", ["active.srt"], {"active.srt": 0})
    assert task is not None
    assert window.translation_controller._translation_tasks.attach_worker(task, worker)
    assert window.translation_controller._translation_tasks.mark_running(task)
    window.translation_controller._batch_worker = worker
    monkeypatch.setattr(window.translation_controller, "_queue_imported_paths_in_active_batch", lambda paths: 0)

    window.translation_controller._on_online_subtitle_ready(SubtitleHandoff(srt_path))

    assert worker.stop_calls == 0
    assert window.translation_controller._subtitle_batch_translate_pending is False
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(srt_path),)
    window.translation_controller._batch_worker = None


def test_deferred_whisper_batch_translation_runs_once(translation_with_producers, monkeypatch, tmp_path):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    window.translation_controller._whisper_batch_translate_pending = True
    path = tmp_path / "deferred-new.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(path)], origin="whisper")
    document_id = window.translation_controller._translation_session_manager.document_id_for_path(str(path))
    window.translation_controller._new_whisper_document_ids = {document_id}
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: calls.append(kwargs["_request"].document_ids))

    window.translation_controller._start_deferred_whisper_batch_translation()
    window.translation_controller._start_deferred_whisper_batch_translation()

    assert calls == [(document_id,)]


@pytest.mark.parametrize("task_kind", ["single", "retranslate"])
def test_deferred_whisper_translation_waits_for_other_translation_cleanup(
    translation_with_producers, monkeypatch, tmp_path, task_kind
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)

    class FinishedWorker:
        def isRunning(self):
            return False

    worker = FinishedWorker()
    task = window.translation_controller._translation_tasks.try_start(task_kind, ["active.srt"], {"active.srt": 0})
    assert task is not None
    assert window.translation_controller._translation_tasks.attach_worker(task, worker)
    assert window.translation_controller._translation_tasks.mark_running(task)
    if task_kind == "single":
        window.translation_controller._worker = worker
        cleanup = window.translation_controller._on_translation_worker_finished
    else:
        window.translation_controller._retranslate_worker = worker
        cleanup = window.translation_controller._on_retranslate_worker_finished

    srt_path = tmp_path / f"during-{task_kind}.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: calls.append(True)
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._start_deferred_whisper_batch_translation()

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert calls == []
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(srt_path)),)

    cleanup(worker)

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert calls == [True]


def test_deferred_whisper_translation_resumes_after_cancelled_close(
    isolated_main_window, monkeypatch, tmp_path
):
    window = isolated_main_window
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    window.translation_controller._whisper_batch_translate_pending = True
    source = tmp_path / "cancel-close-new.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], origin="whisper")
    document_id = window.translation_controller._translation_session_manager.document_id_for_path(str(source))
    window.translation_controller._new_whisper_document_ids = {document_id}
    window.translation_controller._translation_tasks.begin_closing()
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: calls.append(kwargs["_request"].document_ids))

    window.translation_controller._start_deferred_whisper_batch_translation()

    assert window.translation_controller._whisper_batch_translate_pending is True
    assert calls == []

    window._cancel_translation_closing()

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert calls == [(document_id,)]


def test_batch_translate_entry_starts_only_one_worker(translation_workspace, monkeypatch, tmp_path):
    class FakeBatchWorker(QObject):
        log_signal = Signal(str)
        # 与真实 worker 同一契约：进度是单个结构化事件对象。
        progress_signal = Signal(object)
        batch_signal = Signal(object)
        loaded_signal = Signal()
        file_start_signal = Signal(str)
        file_done_signal = Signal(str, dict, str, object)
        finished_signal = Signal(object, bool)
        error_signal = Signal(str)
        finished = Signal()
        created = []

        def __init__(self, *args, **kwargs):
            super().__init__()
            self.run_id = "fake-run"
            self.srt_paths = list(kwargs.get("srt_paths") or [])
            self.running = False
            self.stop_called = False
            type(self).created.append(self)

        def start(self):
            self.running = True

        def isRunning(self):
            return self.running

        def stop(self):
            self.stop_called = True

    window = translation_workspace
    srt_path = tmp_path / "pending.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.chk_translate_filename.setChecked(False)
    monkeypatch.setattr("gui.translation_workspace_controller.BatchTranslateWorker", FakeBatchWorker)

    window.translation_controller._on_batch_translate_all()
    window.translation_controller._on_batch_translate_all()

    assert len(FakeBatchWorker.created) == 1
    assert window.translation_controller._batch_worker is FakeBatchWorker.created[0]
    assert window.workspace_page.btn_import_subtitles.isEnabled()
    assert window.workspace_page.btn_import_subtitles.isEnabled()
    window.translation_controller._batch_worker.running = False
    window.translation_controller._batch_worker = None


def test_batch_auto_export_without_output_dir_starts(translation_workspace, monkeypatch, tmp_path):
    class FakeBatchWorker(QObject):
        log_signal = Signal(str)
        # 与真实 worker 同一契约：进度是单个结构化事件对象。
        progress_signal = Signal(object)
        batch_signal = Signal(object)
        loaded_signal = Signal()
        file_start_signal = Signal(str)
        file_done_signal = Signal(str, dict, str, object)
        finished_signal = Signal(object, bool)
        error_signal = Signal(str)
        finished = Signal()
        created = []

        def __init__(self, *args, **kwargs):
            super().__init__()
            self.run_id = "fake-run"
            self.srt_paths = list(kwargs.get("srt_paths") or [])
            self.running = False
            type(self).created.append(self)

        def start(self):
            self.running = True

        def isRunning(self):
            return self.running

        def stop(self):
            pass

    messages = []

    def fake_ask(*args, **kwargs):
        messages.append(args)
        return False

    window = translation_workspace
    srt_path = tmp_path / "pending.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.chk_translate_filename.setChecked(False)
    window.chk_auto_export.setChecked(True)
    window.batch_output_edit.clear()
    monkeypatch.setattr("gui.translation_workspace_controller.BatchTranslateWorker", FakeBatchWorker)
    monkeypatch.setattr("gui.translation_workspace_controller.ask", fake_ask)

    window.translation_controller._on_batch_translate_all()

    assert len(FakeBatchWorker.created) == 1
    assert messages == []
    window.translation_controller._batch_worker.running = False
    window.translation_controller._batch_worker = None


def test_batch_auto_export_without_output_dir_uses_input_parent(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    srt_path = tmp_path / "nested" / "pending.srt"
    srt_path.parent.mkdir()
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    document = window.translation_controller._document_manager.get(str(srt_path))
    assert document is not None
    document.translations = {1: "你好", 2: "世界"}
    window.chk_auto_export.setChecked(True)
    window.batch_output_edit.clear()
    submitted = []
    window.translation_controller._batch_auto_export_stems = {str(srt_path): "pending"}
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda tasks, automatic: submitted.extend(tasks)
    )

    window.translation_controller._submit_auto_export(str(srt_path), document)

    assert submitted[0]["output_dir"] == str(srt_path.parent)
    window.translation_controller._batch_worker = None


def test_old_batch_worker_cannot_clear_current_worker_or_start_deferred_translation(
    translation_workspace, monkeypatch
):
    window = translation_workspace
    old_worker = object()
    current_worker = object()
    window.translation_controller._batch_worker = current_worker
    window.translation_controller._whisper_batch_translate_pending = True
    started = []
    monkeypatch.setattr(window.translation_controller, "_start_deferred_whisper_batch_translation", lambda: started.append(True)
    )

    window.translation_controller._on_batch_worker_finished(old_worker)
    window.translation_controller._on_batch_error(old_worker, "late error")

    assert window.translation_controller._batch_worker is current_worker
    assert started == []
    window.translation_controller._batch_worker = None


def test_stop_targets_the_current_batch_worker(translation_workspace):
    class FakeBatchWorker:
        def __init__(self):
            self.stop_called = False

        def stop(self):
            self.stop_called = True

    window = translation_workspace
    worker = FakeBatchWorker()
    window.translation_controller._batch_worker = worker

    window.translation_controller._on_stop()

    assert worker.stop_called is True
    window.translation_controller._batch_worker = None


def test_whisper_results_are_not_imported_or_translated_when_automation_is_disabled(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(False)
    srt_path = tmp_path / "transcribed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    imported = []
    translated = []
    _record_subtitle_imports(window, monkeypatch, imported)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: translated.append(True)
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert imported == []
    assert translated == []


def test_whisper_results_are_imported_and_translated_when_automation_is_enabled(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    srt_path = tmp_path / "transcribed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    imported = []
    translated = []

    def on_batch_translate_all(*args, **kwargs):
        translated.append(kwargs.get("accept_dynamic_inputs", False))

    _record_subtitle_imports(window, monkeypatch, imported)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", on_batch_translate_all)

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert imported == [[str(srt_path)]]
    assert translated == [True]


def test_whisper_closed_before_first_file_starts_a_finite_batch(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    srt_path = tmp_path / "late-after-close.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    started = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: started.append(kwargs.get("accept_dynamic_inputs", False)),
    )

    window.translation_controller._on_whisper_transcribe_producer_closed()
    window.translation_controller._on_whisper_transcribe_producer_closed()
    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))

    assert started == [False]


def test_whisper_closed_batch_recovery_is_finite_and_next_session_streams(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    page = window.whisper_transcribe_page
    page.auto_translate_results_check.setChecked(True)
    recovered = tmp_path / "recovered-after-close.srt"
    next_session = tmp_path / "next-session.srt"
    recovered.write_text(_MINIMAL_SRT, encoding="utf-8")
    next_session.write_text(_MINIMAL_SRT, encoding="utf-8")
    started = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: started.append(kwargs.get("accept_dynamic_inputs", False)),
    )

    window.translation_controller._on_whisper_transcribe_producer_closed()
    window.translation_controller._on_whisper_transcribe_batch_finished([str(recovered)])
    page._transcription_session_active = True
    window.translation_controller._on_whisper_transcribe_file_finished(str(next_session))

    assert started == [False, True]


def test_whisper_results_defer_when_batch_worker_reference_exists(
    translation_with_producers, monkeypatch, tmp_path
):
    class EndingStreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def isRunning(self):
            return False

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            return 0

    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    window.translation_controller._whisper_stream_worker_started = True
    worker = EndingStreamWorker()
    _register_stream_test_worker(window, worker)
    srt_path = tmp_path / "transcribed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    translated = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: translated.append(kwargs)
    )

    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert translated == []
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(srt_path)),)
    assert window.translation_controller._deferred_translation_requests[0].live_input_policy == "producer"
    worker.running = False
    task = window.translation_controller._translation_tasks.task_for_worker(worker)
    if task is not None:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._translation_tasks.cleanup(task, worker)
    window.translation_controller._batch_worker = None
    window.translation_controller._whisper_stream_worker = None
    window.translation_controller._whisper_stream_worker_started = False


def test_whisper_result_joins_an_ordinary_running_batch(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    srt_path = tmp_path / "ordinary-batch-result.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    queued = []
    monkeypatch.setattr(window.translation_controller, "_queue_imported_paths_in_active_batch",
        lambda paths: queued.extend(paths) or len(paths),
    )
    window.translation_controller._batch_worker = object()

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))

    assert queued == [str(srt_path)]
    assert window.translation_controller._whisper_batch_translate_pending is False
    window.translation_controller._batch_worker = None


def test_whisper_stream_add_paths_race_defers_to_next_batch(
    translation_with_producers, monkeypatch, tmp_path
):
    class RaceStreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def isRunning(self):
            return True

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            return 0

    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    worker = RaceStreamWorker()
    _register_stream_test_worker(window, worker)
    window.translation_controller._whisper_stream_worker_started = True
    srt_path = tmp_path / "race.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    translated = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: translated.append(kwargs)
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert translated == []
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(srt_path)),)
    assert window.translation_controller._deferred_translation_requests[0].live_input_policy == "producer"
    worker.running = False
    task = window.translation_controller._translation_tasks.task_for_worker(worker)
    if task is not None:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._translation_tasks.cleanup(task, worker)
    window.translation_controller._batch_worker = None
    window.translation_controller._whisper_stream_worker = None
    window.translation_controller._whisper_stream_worker_started = False


def test_whisper_results_are_imported_once_when_both_signals_fire(qtbot, monkeypatch, tmp_path):
    window = MainWindow()
    qtbot.addWidget(window)
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    srt_path = tmp_path / "transcribed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    imported = []
    _record_subtitle_imports(window, monkeypatch, imported)

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert imported == [[str(srt_path)]]


def test_whisper_sub_batch_uses_output_paths_only_for_deduplicated_recovery(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    srt_path = tmp_path / "recovered.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    imported = []
    _record_subtitle_imports(window, monkeypatch, imported)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: None)

    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])
    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert imported == [[str(srt_path)]]

    window.translation_controller._on_whisper_transcribe_producer_closed()


def test_whisper_deduplication_rotates_when_a_new_producer_session_starts(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    page = window.whisper_transcribe_page
    page.auto_translate_results_check.setChecked(True)
    page._transcription_session_active = True
    srt_path = tmp_path / "same-output.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    imported = []
    _record_subtitle_imports(window, monkeypatch, imported)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda *args, **kwargs: None)

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    page._transcription_session_active = False
    window.translation_controller._on_whisper_transcribe_producer_closed()
    page._transcription_session_active = True
    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))

    assert imported == [[str(srt_path)], [str(srt_path)]]


def test_streaming_whisper_result_exports_under_its_translated_stem(
    isolated_main_window, monkeypatch, tmp_path
):
    """A late Whisper result must not export under the source stem.

    Doing so wrote the translation to ``<source>.srt`` and pushed the source
    SRT to ``<source> - 副本（1）.srt`` during packaging.
    """
    class StreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def isRunning(self):
            return True

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            return len(inputs)

    window = isolated_main_window
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    window.chk_auto_export.setChecked(True)
    window.chk_translate_filename.setChecked(True)
    worker = StreamWorker()
    _register_stream_test_worker(window, worker)
    window.translation_controller._whisper_stream_worker_started = True

    srt_path = tmp_path / "episode.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    pending_callbacks = []
    monkeypatch.setattr(window.translation_controller, "_request_translated_stems",
        lambda paths, on_ready, on_cancel=None: pending_callbacks.append(
            (list(paths), on_ready)
        ),
    )
    submitted = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda tasks, automatic: submitted.extend(tasks)
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    document = window.translation_controller._document_manager.get(str(srt_path))
    assert document is not None
    document.translations = {1: "你好", 2: "世界"}
    assert pending_callbacks and pending_callbacks[0][0] == [str(srt_path)]

    # Delay the compatibility callback while the submission title arrives.
    window.translation_controller._submit_auto_export(str(srt_path), document)
    assert submitted == []
    assert str(srt_path) in window.translation_controller._deferred_auto_export_paths

    _seed_filename_submission_title(window, str(srt_path), "剧集")
    pending_callbacks[0][1]({str(srt_path): "过期前缀_episode"})

    assert [task["stem"] for task in submitted] == ["剧集_episode"]
    assert window.translation_controller._deferred_auto_export_paths == set()
    worker.running = False
    task = window.translation_controller._translation_tasks.task_for_worker(worker)
    if task is not None:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._translation_tasks.cleanup(task, worker)
    window.translation_controller._batch_worker = None
    window.translation_controller._whisper_stream_worker = None
    window.translation_controller._whisper_stream_worker_started = False


def test_whisper_batch_finished_does_not_close_dynamic_inputs(translation_with_producers):
    class StreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def __init__(self):
            self.close_calls = 0

        def isRunning(self):
            return True

        def close_dynamic_inputs(self):
            self.close_calls += 1
            self._dynamic_inputs_closed = True

    window = translation_with_producers
    worker = StreamWorker()
    _register_stream_test_worker(window, worker)

    window.translation_controller._on_whisper_transcribe_batch_finished([])

    assert worker.close_calls == 0


def test_whisper_producer_close_closes_dynamic_inputs_once(translation_with_producers):
    class StreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def __init__(self):
            self.close_calls = 0

        def isRunning(self):
            return True

        def close_dynamic_inputs(self):
            self.close_calls += 1
            self._dynamic_inputs_closed = True

    window = translation_with_producers
    worker = StreamWorker()
    _register_stream_test_worker(window, worker)

    window.translation_controller._on_whisper_transcribe_producer_closed()
    window.translation_controller._on_whisper_transcribe_producer_closed()

    assert worker.close_calls == 1
    assert worker._dynamic_inputs_closed is True


def test_whisper_auto_export_count_is_initialized_once_for_deferred_follow_up(
    translation_with_producers
):
    window = translation_with_producers
    window.chk_auto_export.setChecked(True)
    first = "first.srt"
    second = "second.srt"

    window.translation_controller._prepare_batch_auto_export_tracking({first: "first"})
    window.translation_controller._on_batch_export_file_done(first, "first-out.srt", {}, automatic=True)
    # 「保留」由启动该批的调用方显式传入，实例标志只是它到入口的传递通道。
    window.translation_controller._prepare_batch_auto_export_tracking({second: "second"}, preserve=True)

    assert window.translation_controller._batch_auto_exported_count == 1
    assert first in window.translation_controller._batch_auto_export_completed_paths
    assert window.translation_controller._batch_auto_export_stems == {first: "first", second: "second"}

    window.translation_controller._on_batch_export_file_done(second, "second-out.srt", {}, automatic=True)
    assert window.translation_controller._batch_auto_exported_count == 2
    window.translation_controller._batch_translation_finished = True
    window.translation_controller._update_auto_export_completion_status()
    assert "已自动导出 2 个文件" in window.workspace_page.progress_label.text()


class _StemTrackingFakeBatchWorker(QObject):
    """记账测试只需要一个能被 start_batch 挂上去的壳，不真跑翻译。"""

    log_signal = Signal(str)
    # 与真实 worker 同一契约：进度是单个结构化事件对象。
    progress_signal = Signal(object)
    batch_signal = Signal(object)
    loaded_signal = Signal()
    file_start_signal = Signal(str)
    file_done_signal = Signal(str, dict, str, object)
    finished_signal = Signal(object, bool)
    error_signal = Signal(str)
    finished = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.run_id = "fake-run"
        self.srt_paths = list(kwargs.get("srt_paths") or [])
        self.running = False

    def start(self):
        self.running = True

    def isRunning(self):
        return self.running

    def stop(self):
        pass


def _arm_batch_with_one_exported_file(window, monkeypatch, tmp_path):
    """先记满一批（1 个已自动导出），再排一个待翻译文件并拦下文件名翻译。

    返回 (已导出路径, 新文件路径, 待回调列表)。
    """
    monkeypatch.setattr(
        "gui.translation_workspace_controller.BatchTranslateWorker", _StemTrackingFakeBatchWorker
    )
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.chk_auto_export.setChecked(True)

    exported = "first.srt"
    window.translation_controller._prepare_batch_auto_export_tracking({exported: "first"})
    window.translation_controller._on_batch_export_file_done(exported, "first-out.srt", {}, automatic=True)
    assert window.translation_controller._batch_auto_exported_count == 1

    srt_path = tmp_path / "second.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])

    pending = []
    monkeypatch.setattr(window.translation_controller, "_request_translated_stems",
        lambda paths, on_ready, on_cancel=None: pending.append(
            (list(paths), on_ready)
        ),
    )
    return exported, str(srt_path), pending


def test_deferred_whisper_follow_up_keeps_tracking_when_stems_arrive_async(
    translation_with_producers, monkeypatch, tmp_path
):
    """异步返回的译名不能把上一个 Whisper worker 的自动导出记账抹掉。

    开了「翻译文件名」时 `_request_translated_stems` 走后台 worker，
    `_on_batch_translate_all` 早就返回了，所以「保留记账」的决定必须随本次启动
    一起传下去，否则回调跑到时计数已被清零，最终提示会少报导出数量。
    """
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    exported, new_path, pending = _arm_batch_with_one_exported_file(
        window, monkeypatch, tmp_path
    )

    window.translation_controller._new_whisper_document_ids = {window.translation_controller._translation_session_manager.document_id_for_path(new_path)}
    window.translation_controller._whisper_batch_translate_pending = True
    window.translation_controller._start_deferred_whisper_batch_translation()

    assert pending and pending[0][0] == [new_path]
    pending[0][1]({new_path: "第二集_second"})

    assert window.translation_controller._batch_auto_exported_count == 1
    assert exported in window.translation_controller._batch_auto_export_completed_paths
    assert window.translation_controller._batch_auto_export_stems == {
        exported: "first",
        new_path: "第二集_second",
    }

    window.translation_controller._on_batch_export_file_done(new_path, "second-out.srt", {}, automatic=True)
    assert window.translation_controller._batch_auto_exported_count == 2
    window.translation_controller._batch_worker = None


def test_normal_batch_translation_resets_tracking_when_stems_arrive_async(
    translation_workspace, monkeypatch, tmp_path
):
    """普通批次照旧清零：保留只属于延后的 Whisper 跟进批次。"""
    window = translation_workspace
    exported, new_path, pending = _arm_batch_with_one_exported_file(
        window, monkeypatch, tmp_path
    )

    window.translation_controller._on_batch_translate_all()

    assert pending and pending[0][0] == [new_path]
    pending[0][1]({new_path: "第二集_second"})

    assert window.translation_controller._batch_auto_exported_count == 0
    assert exported not in window.translation_controller._batch_auto_export_completed_paths
    assert window.translation_controller._batch_auto_export_stems == {new_path: "第二集_second"}
    window.translation_controller._batch_worker = None


def test_auto_export_failure_does_not_prevent_other_success_or_final_count(
    translation_workspace
):
    window = translation_workspace
    window.chk_auto_export.setChecked(True)
    window.translation_controller._prepare_batch_auto_export_tracking({})
    window.translation_controller._batch_translation_finished = True
    failed_worker = object()
    successful_worker = object()
    window.translation_controller._batch_auto_export_workers.update({failed_worker, successful_worker})
    window.translation_controller._batch_export_workers.update({failed_worker, successful_worker})

    window.translation_controller._on_batch_export_file_error("failed.srt", "disk full", automatic=True)
    window.translation_controller._on_batch_export_worker_finished(failed_worker, automatic=True)
    window.translation_controller._on_batch_export_file_done("ok.srt", "ok-out.srt", {}, automatic=True)
    window.translation_controller._on_batch_export_worker_finished(successful_worker, automatic=True)

    assert window.translation_controller._batch_auto_exported_count == 1
    assert window.translation_controller._batch_auto_export_inflight_paths == set()
    assert window.translation_controller._batch_auto_export_succeeded_paths == {"ok.srt"}
    assert window.translation_controller._batch_auto_export_failed_paths == {"failed.srt": "disk full"}
    assert "已自动导出 1 个文件" in window.workspace_page.progress_label.text()
    assert "自动导出失败 1 个" in window.workspace_page.progress_label.text()
    assert "可重试" in window.workspace_page.progress_label.text()


def test_failed_auto_export_can_be_submitted_again(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    source = tmp_path / "retry.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(source)])
    document = window.translation_controller._document_manager.get(str(source))
    document.translations = {1: "你好", 2: "世界"}
    window.chk_auto_export.setChecked(True)
    window.translation_controller._prepare_batch_auto_export_tracking({str(source): "retry"})
    submissions = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export",
        lambda tasks, automatic: submissions.append((tasks, automatic)),
    )

    window.translation_controller._submit_auto_export(str(source), document)
    window.translation_controller._on_batch_export_file_error(str(source), "disk full", automatic=True)
    window.translation_controller._submit_auto_export(str(source), document)

    assert len(submissions) == 2
    assert str(source) in window.translation_controller._batch_auto_export_inflight_paths
    assert str(source) not in window.translation_controller._batch_auto_export_failed_paths


def test_auto_export_start_failure_settles_as_retryable_failure(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    source = tmp_path / "start-failure.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(source)])
    document = window.translation_controller._document_manager.get(str(source))
    document.translations = {1: "你好", 2: "世界"}
    window.chk_auto_export.setChecked(True)
    window.translation_controller._prepare_batch_auto_export_tracking({str(source): "start-failure"})

    class FailingExportWorker:
        def __init__(self, tasks):
            raise RuntimeError("thread unavailable")

    monkeypatch.setattr("gui.translation_workspace_controller.BatchExportWorker", FailingExportWorker)

    window.translation_controller._submit_auto_export(str(source), document)

    assert window.translation_controller._batch_auto_export_inflight_paths == set()
    assert window.translation_controller._batch_auto_export_failed_paths == {
        str(source): "thread unavailable"
    }


def test_dynamic_batch_rejection_releases_stream_start_latch(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    source = tmp_path / "rejected.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(source)])
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    monkeypatch.setattr(window.translation_controller, "_begin_translation_task", lambda *args: (None, None))

    window.translation_controller._on_batch_translate_all(accept_dynamic_inputs=True)

    assert window.translation_controller._whisper_stream_start_pending is False


def test_batch_worker_constructor_failure_releases_start_latches(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    source = tmp_path / "constructor-failure.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(source)])
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.chk_translate_filename.setChecked(False)
    monkeypatch.setattr(
        "gui.translation_workspace_controller.BatchTranslateWorker",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("constructor failed")),
    )

    window.translation_controller._on_batch_translate_all(accept_dynamic_inputs=True)

    assert window.translation_controller._batch_start_pending is False
    assert window.translation_controller._whisper_stream_start_pending is False
    assert window.translation_controller._translation_tasks.active_task() is None


def test_batch_preparation_exception_releases_start_latches(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    source = tmp_path / "preparation-failure.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(source)])
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.chk_translate_filename.setChecked(False)
    monkeypatch.setattr(window.translation_controller, "_task_input_for",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("snapshot failed")),
    )

    window.translation_controller._on_batch_translate_all(accept_dynamic_inputs=True)

    assert window.translation_controller._batch_start_pending is False
    assert window.translation_controller._whisper_stream_start_pending is False
    assert window.translation_controller._translation_tasks.active_task() is None


def test_cancelled_filename_setup_releases_batch_latches(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    source = tmp_path / "cancelled-name.srt"
    source.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(source)])
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.chk_auto_export.setChecked(True)
    callbacks = []
    monkeypatch.setattr(window.translation_controller, "_request_translated_stems",
        lambda paths, on_ready, on_cancel=None: callbacks.append(on_cancel),
    )

    window.translation_controller._on_batch_translate_all(accept_dynamic_inputs=True)
    callbacks[0]()

    assert window.translation_controller._batch_start_pending is False
    assert window.translation_controller._whisper_stream_start_pending is False
    assert window.translation_controller._translation_tasks.active_task() is None


def test_proper_noun_sync_preserves_explicit_disabled_preference(
    translation_workspace
):
    window = translation_workspace
    window.proper_noun_manager.set_items([])
    window._sync_proper_noun_ui()
    window._use_proper_noun_preference = False
    window.proper_noun_manager.set_items([ProperNounEntry("Alice", "爱丽丝")])

    window._sync_proper_noun_ui()

    assert window.chk_use_proper_nouns.isEnabled() is True
    assert window.chk_use_proper_nouns.isChecked() is False


def test_final_auto_export_status_waits_for_translation_worker_cleanup(
    translation_workspace
):
    window = translation_workspace
    window.chk_auto_export.setChecked(True)
    window.translation_controller._prepare_batch_auto_export_tracking({})
    window.translation_controller._batch_translation_finished = True
    translation_worker = object()
    export_worker = object()
    window.translation_controller._batch_worker = translation_worker
    window.translation_controller._batch_auto_export_workers.add(export_worker)
    window.translation_controller._batch_export_workers.add(export_worker)
    window.translation_controller._on_batch_export_file_done("done.srt", "done-out.srt", {}, automatic=True)
    window.translation_controller._on_batch_export_worker_finished(export_worker, automatic=True)

    assert "已自动导出" not in window.workspace_page.progress_label.text()

    window.translation_controller._batch_worker = None
    window.translation_controller._update_auto_export_completion_status()

    assert "已自动导出 1 个文件" in window.workspace_page.progress_label.text()


def test_whisper_result_is_added_only_to_running_stream_worker(
    translation_with_producers, monkeypatch, tmp_path
):
    class StreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def __init__(self):
            self.added = []

        def isRunning(self):
            return True

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            self.added.extend(task_input.path for task_input in inputs)
            return len(inputs)

    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    worker = StreamWorker()
    _register_stream_test_worker(window, worker)
    srt_path = tmp_path / "streamed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))

    assert worker.added == [str(srt_path)]
    assert window.translation_controller._whisper_batch_translate_pending is False


@pytest.mark.parametrize("running, closed", [(True, True), (False, False)])
def test_whisper_result_defers_when_stream_cannot_accept_inputs(
    translation_with_producers, monkeypatch, tmp_path, running, closed
):
    class StreamWorker:
        _allow_dynamic_inputs = True

        def __init__(self):
            self._dynamic_inputs_closed = closed
            self.add_calls = 0

        def isRunning(self):
            return running

        def add_inputs(self, inputs, *, operation_bindings=None, checkpoint_sinks=None):
            self.add_calls += 1
            return 0

    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    worker = StreamWorker()
    _register_stream_test_worker(window, worker)
    srt_path = tmp_path / "deferred.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    restarted = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: restarted.append(kwargs),
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))

    assert worker.add_calls == (1 if running else 0)
    assert window.translation_controller._whisper_batch_translate_pending is False
    assert restarted == []
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(srt_path)),)
    assert window.translation_controller._deferred_translation_requests[0].live_input_policy == "producer"


def test_whisper_result_restarts_when_manual_batch_cannot_accept_it(
    translation_with_producers, monkeypatch, tmp_path
):
    class ManualWorker:
        def isRunning(self):
            return True

    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    worker = ManualWorker()
    _register_stream_test_worker(window, worker)
    srt_path = tmp_path / "manual-batch.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    restarted = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: restarted.append(kwargs),
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert restarted == []
    assert window.translation_controller._deferred_translation_requests[0].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(srt_path)),)


def test_whisper_producer_close_records_close_while_stream_initializes(
    translation_with_producers, monkeypatch, tmp_path
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    window.translation_controller._whisper_stream_start_pending = True
    srt_path = tmp_path / "initializing.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    window.translation_controller._on_whisper_transcribe_batch_finished([str(srt_path)])

    assert window.translation_controller._whisper_stream_close_pending is False

    window.translation_controller._on_whisper_transcribe_producer_closed()

    assert window.translation_controller._whisper_stream_close_pending is True


def test_late_whisper_result_after_worker_exit_runs_next_batch(
    translation_with_producers, monkeypatch, tmp_path
):
    class ExitedStreamWorker:
        _allow_dynamic_inputs = True
        _dynamic_inputs_closed = False

        def isRunning(self):
            return False

    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    worker = ExitedStreamWorker()
    _register_stream_test_worker(window, worker)
    window.translation_controller._whisper_stream_worker_started = True
    srt_path = tmp_path / "late.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    started = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: started.append(kwargs),
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(srt_path))
    window.translation_controller._on_batch_worker_finished(worker)

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert len(started) == 1
    assert started[0]["accept_dynamic_inputs"] is True
    assert started[0]["_request"].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(srt_path)),)


@pytest.mark.serial
def test_watched_folder_delayed_second_video_uses_idle_dynamic_translation_worker(
    isolated_main_window, monkeypatch, tmp_path, qtbot
):
    """A later watched-file result joins the live worker before A is released."""
    window = isolated_main_window
    page = window.whisper_transcribe_page
    window.api_config.base_url = "https://example.invalid/v1"
    window.api_config.model = "test-model"
    window.batch_thread_spin.setValue(2)
    window.chk_auto_export.setChecked(False)
    page.auto_import_edit.setText(str(tmp_path))

    a_started = threading.Event()
    b_started = threading.Event()
    release_a = threading.Event()
    translated_by = {}
    translated_workers = {}
    close_calls = []

    def translate(self, task_input, *args, **kwargs):
        path = task_input.path
        name = Path(path).name
        translated_by[name] = threading.get_ident()
        translated_workers[name] = self
        if name == "a.srt":
            a_started.set()
            assert release_a.wait(5), "test cleanup did not release a.srt"
        else:
            b_started.set()
        return {"path": path, "subtitles": [], "translations": {}, "error": None}

    original_close = BatchTranslateWorker.close_dynamic_inputs

    def record_close(worker):
        close_calls.append(worker)
        return original_close(worker)

    monkeypatch.setattr(BatchTranslateWorker, "_translate_one_file", translate)
    monkeypatch.setattr(BatchTranslateWorker, "close_dynamic_inputs", record_close)
    discovered = []
    # Monitoring freezes the session before its first input, so new files now
    # enter the job launcher directly. Keep synthetic WAVs out of real workers.
    monkeypatch.setattr(page, "_launch_job", lambda path: discovered.append([path]))

    video_a = tmp_path / "video-a.wav"
    video_b = tmp_path / "video-b.wav"
    a_srt = tmp_path / "a.srt"
    b_srt = tmp_path / "b.srt"
    video_a.write_bytes(b"RIFF")
    a_srt.write_text(_MINIMAL_SRT, encoding="utf-8")

    page._start_monitor()
    try:
        # The monitor discovers A, and Whisper reports its produced SRT.
        page._apply_discovered([str(video_a)])
        assert discovered == [[str(video_a)]]
        page.transcribe_finished.emit(str(a_srt))
        qtbot.waitUntil(
            lambda: isinstance(window.translation_controller._batch_worker, BatchTranslateWorker)
            and a_started.is_set(),
            timeout=2000,
        )
        worker = window.translation_controller._batch_worker
        assert isinstance(worker, BatchTranslateWorker)
        assert translated_workers["a.srt"] is worker

        # Draining the current Whisper sub-batch must not close the live queue.
        page.batch_finished.emit([str(a_srt)])
        assert page._auto_import_enabled is True
        assert close_calls == []

        # A later video is discovered while A is intentionally still blocked.
        video_b.write_bytes(b"RIFF")
        b_srt.write_text(_MINIMAL_SRT, encoding="utf-8")
        page._apply_discovered([str(video_b)])
        page.transcribe_finished.emit(str(b_srt))
        qtbot.waitUntil(b_started.is_set, timeout=2000)
        assert not release_a.is_set()
        assert translated_by["a.srt"] != translated_by["b.srt"]
        assert window.translation_controller._batch_worker is worker
        assert translated_workers["b.srt"] is worker

        # Stopping the producer closes inputs; releasing A lets the worker exit.
        page._stop_monitor()
        assert close_calls == [worker]
        release_a.set()
        qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)
        qtbot.waitUntil(lambda: window.translation_controller._batch_worker is None, timeout=3000)
    finally:
        release_a.set()
        if page._auto_import_enabled:
            page._stop_monitor()
        worker = window.translation_controller._batch_worker
        if isinstance(worker, BatchTranslateWorker) and worker.isRunning():
            worker.stop()
            worker.wait(3000)


def test_whisper_config_loads_invalid_values_and_falls_back(monkeypatch, tmp_path):
    params = load_params({
        "whisper_transcribe": {
            "vad": {
                "enabled": "false",
                "threshold": 1.5,
                "min_speech_duration_ms": -1,
            },
            "timestamp_repair": {
                "enabled": "yes",
                "min_duration_ms": "bad",
                "max_duration_ratio": -1.0,
            },
            "srt_postprocess": {
                "remove_punctuation_only_cues": "no",
                "remove_trailing_period": "yes",
            },
            "whisper_cli": {
                "model": 123,
                "language": "",
                "translate": "true",
                "output_format": "xyz",
                "threads": "five",
                "temperature": float("inf"),
            },
        }
    })
    assert params["vad"]["enabled"] is True
    assert params["vad"]["threshold"] == DEFAULT_VAD["threshold"]
    assert params["vad"]["min_speech_duration_ms"] == 300
    assert params["timestamp_repair"]["enabled"] is True
    assert params["timestamp_repair"]["min_duration_ms"] == 800
    assert params["timestamp_repair"]["max_duration_ratio"] == 2.0
    assert params["srt_postprocess"]["remove_punctuation_only_cues"] is True
    assert params["srt_postprocess"]["remove_trailing_period"] is DEFAULT_SRT_POSTPROCESS["remove_trailing_period"]
    assert params["whisper_cli"]["model"] == ""
    assert params["whisper_cli"]["language"] == "auto"
    assert params["whisper_cli"]["translate"] is False
    assert params["whisper_cli"]["output_format"] == "srt"
    assert params["whisper_cli"]["threads"] == 4
    assert params["whisper_cli"]["temperature"] == 0.0


def test_whisper_advanced_integer_ranges_preserve_negative_one_context_only():
    params = load_params({
        "whisper_transcribe": {
            "whisper_cli": {
                "threads": 0,
                "processors": -1,
                "offset_t": -1,
                "duration": -1,
                "max_context": -1,
                "best_of": 0,
                "beam_size": 0,
            }
        }
    })

    for key in ("threads", "processors", "offset_t", "duration", "best_of", "beam_size"):
        assert params["whisper_cli"][key] == DEFAULT_WHISPER_CLI[key]
    # -1 是 max_context 的合法哨兵（不限上下文），要原样保留而不是当成越界回落。
    assert params["whisper_cli"]["max_context"] == -1

    # 只有真正越界（< -1）才回落默认值。这里原先喂的是 -2 却断言结果为 -1：当时
    # 默认值恰好也是 -1，于是"保留 -1"其实从未被验证过，靠的是回落碰巧同值。
    out_of_range = load_params({
        "whisper_transcribe": {"whisper_cli": {"max_context": -2}}
    })
    assert out_of_range["whisper_cli"]["max_context"] == DEFAULT_WHISPER_CLI["max_context"]


def test_whisper_cli_has_no_double_negative_gpu_flag_and_rejects_negative_timeout():
    parser = build_parser()
    assert "--no-no-gpu" not in parser.format_help()
    with pytest.raises(SystemExit):
        parser.parse_args(["--input", "audio.wav", "--timeout", "-1"])


def test_timestamp_repair_replace_failure_cleans_temporary_file(monkeypatch, tmp_path):
    srt_path = tmp_path / "long.srt"
    srt_path.write_text(
        "1\n00:00:00,000 --> 00:00:20,000\nHi.\n\n",
        encoding="utf-8",
    )
    original_replace = Path.replace

    def fail_repair_replace(self, target):
        if self.name.endswith(".tmp_repair"):
            raise OSError("replace failed")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_repair_replace)

    with pytest.raises(OSError, match="replace failed"):
        repair_srt_timestamps(srt_path)

    assert not (tmp_path / "long.srt.tmp_repair").exists()


def test_resolve_model_raises_domain_error_when_missing(monkeypatch):
    monkeypatch.delenv("WHISPER_MODEL", raising=False)
    monkeypatch.setattr("whisper_transcribe.paths._auto_detect_model", lambda: None)
    with pytest.raises(errors.ModelNotFound):
        resolve_model("")


def test_whisper_model_auto_detection_excludes_silero(monkeypatch, tmp_path):
    from whisper_transcribe import paths as whisper_paths

    monkeypatch.delenv("WHISPER_MODEL", raising=False)
    cpp_dir = tmp_path / "Cpp"
    models = cpp_dir / "Models"
    models.mkdir(parents=True)
    (models / "ggml-silero-v6.2.0.bin").write_bytes(b"vad")
    (models / "ggml-base.bin").write_bytes(b"whisper")
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", cpp_dir)
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")

    assert Path(resolve_model()).name == "ggml-base.bin"
    (models / "ggml-base.bin").unlink()
    with pytest.raises(errors.ModelNotFound):
        resolve_model()


def test_resolve_output_dedupe_creates_lock_and_avoids_existing(tmp_path):
    class Args:
        input = str(tmp_path / "audio.wav")
        output = ""
        format = None

    (tmp_path / "audio.srt").write_text("1\n")
    path, fmt, stem, lock = _resolve_output(Args(), "srt")
    assert path == str(tmp_path / "audio_2.srt")
    assert Path(lock).exists()


def test_whisper_lock_records_identity_and_reclaims_only_dead_owner(tmp_path):
    target = tmp_path / "audio.srt"
    stale_lock = target.with_name(target.name + ".whisper.lock")
    stale_lock.write_text(
        json.dumps({"pid": 2_147_483_647, "job_id": "stale"}),
        encoding="utf-8",
    )

    path, lock_path = _dedupe(target, job_id="current-job")
    payload = json.loads(lock_path.read_text(encoding="utf-8"))

    assert path == target
    assert payload == {"pid": os.getpid(), "job_id": "current-job"}
    lock_path.unlink()

    stale_lock.write_text(
        json.dumps({"pid": os.getpid(), "job_id": "live"}),
        encoding="utf-8",
    )
    path, lock_path = _dedupe(target, job_id="other-job")
    try:
        assert path.name == "audio_2.srt"
    finally:
        stale_lock.unlink(missing_ok=True)
        lock_path.unlink(missing_ok=True)


def test_whisper_lock_with_a_live_pid_expires_after_the_recycled_pid_ceiling(tmp_path):
    """认活 PID 不能无限期保护一把锁，否则输出文件名永久漂移。

    宿主被硬杀后锁留在用户媒体目录；PID 号被系统回收给别的进程后，这把锁就永远
    「看起来有主」，`_dedupe` 从此改用 `audio_2.srt`、`_3`……用户要的 `audio.srt`
    再也不会生成，只有 INFO 级日志。年龄上限沿用 `temp_cleanup` 的同一个常量。
    """
    from whisper_transcribe.transcriber import RECYCLED_PID_MAX_AGE_SECONDS

    target = tmp_path / "audio.srt"
    stale_lock = target.with_name(target.name + ".whisper.lock")
    stale_lock.write_text(
        json.dumps({"pid": os.getpid(), "job_id": "hard-killed-host"}),
        encoding="utf-8",
    )
    aged = time.time() - (RECYCLED_PID_MAX_AGE_SECONDS + 3600)
    os.utime(stale_lock, (aged, aged))

    path, lock_path = _dedupe(target, job_id="current-job")
    try:
        # 锁被回收，输出名回到用户真正要的那一个。
        assert path == target
        assert lock_path == stale_lock
        assert json.loads(lock_path.read_text(encoding="utf-8")) == {
            "pid": os.getpid(),
            "job_id": "current-job",
        }
    finally:
        lock_path.unlink(missing_ok=True)

    # 正向对照：同一个活 PID，年龄没到上限时锁仍然有效，输出必须避让。
    stale_lock.write_text(
        json.dumps({"pid": os.getpid(), "job_id": "really-running"}),
        encoding="utf-8",
    )
    fresh = time.time() - (RECYCLED_PID_MAX_AGE_SECONDS - 3600)
    os.utime(stale_lock, (fresh, fresh))
    path, lock_path = _dedupe(target, job_id="other-job")
    try:
        assert path.name == "audio_2.srt"
        assert stale_lock.exists()
    finally:
        stale_lock.unlink(missing_ok=True)
        lock_path.unlink(missing_ok=True)


def test_whisper_command_logging_redacts_sensitive_values():
    from whisper_transcribe.transcriber import _redact_command

    secret_prompt = "PRIVATE PROMPT"
    secret_grammar = "PRIVATE GRAMMAR"
    private_input = "D:/private/person/audio.wav"
    rendered = _redact_command([
        "D:/runtime/whisper-cli.exe",
        "--model", "D:/private/models/model.bin",
        "--vad-model", "D:/private/models/vad.bin",
        "--prompt", secret_prompt,
        "--grammar", secret_grammar,
        "-f", private_input,
        "-of", "D:/private/output/audio",
        "--language", "en",
    ])

    for secret in (secret_prompt, secret_grammar, private_input, "D:/private/models"):
        assert secret not in rendered
    assert "--language en" in rendered
    # 正向对照：脱敏真的替换过。没有这一段，「秘密不在渲染结果里」在
    # _redact_command 返回空串或只返回可执行名时同样恒真。
    assert rendered.count("<redacted>") == 6, rendered
    assert rendered.startswith("whisper-cli.exe ")


def test_whisper_command_logging_redacts_values_that_start_with_a_dash():
    """取值以 `-` 开头时，旧实现既不消费也不脱敏，直接原样进日志。"""
    from whisper_transcribe.transcriber import _redact_command

    rendered = _redact_command([
        "D:/runtime/whisper-cli.exe",
        "--suppress-regex", "-\\d+PRIVATE",
        "--prompt", "-dash leading private prompt",
        "--grammar", "-private.gbnf",
        "--prompt=-inline private prompt",
        "--language", "en",
        "-t", "4",
    ])

    for secret in (
        "-\\d+PRIVATE",
        "-dash leading private prompt",
        "-private.gbnf",
        "-inline private prompt",
    ):
        assert secret not in rendered, f"{secret!r} 泄露: {rendered}"
    assert rendered.count("<redacted>") == 4, rendered
    # 白名单取值仍然保留，否则日志失去诊断价值。
    assert "--language en" in rendered
    assert "-t 4" in rendered


def test_whisper_command_logging_keeps_boolean_flags_intact():
    """布尔 flag 不能把后面那个 flag 当成自己的取值吞掉。"""
    from whisper_transcribe.transcriber import _redact_command

    rendered = _redact_command([
        "D:/runtime/whisper-cli.exe",
        "--language", "en",
        "--output-srt",
        "--print-progress",
        "-ng",
        "--translate",
        "-fa",
        "-ml", "50",
        "-f", "D:/private/audio.wav",
    ])

    assert rendered == (
        "whisper-cli.exe --language en --output-srt --print-progress -ng "
        "--translate -fa -ml 50 -f <redacted>"
    )


def test_core_resolve_output_json_full_uses_actual_json_extension(tmp_path):
    input_path = tmp_path / "audio.wav"
    input_path.write_bytes(b"RIFF")
    output_path, fmt, stem, lock_path = _resolve_output(
        argparse.Namespace(
            input=str(input_path),
            output=str(tmp_path / "out"),
            format="json-full",
        ),
        "srt",
    )
    try:
        assert Path(output_path).suffix == ".json"
        assert fmt == "json-full"
        assert stem == str(Path(output_path).with_suffix(""))
    finally:
        if lock_path:
            Path(lock_path).unlink(missing_ok=True)


def test_transcribe_absolutizes_file_arguments_before_exe_cwd_change(
    monkeypatch, tmp_path
):
    work = tmp_path / "work"
    exe_dir = tmp_path / "runtime"
    work.mkdir()
    exe_dir.mkdir()
    (work / "audio.wav").write_bytes(b"RIFF")
    (work / "model.bin").write_bytes(b"model")
    (work / "vad.bin").write_bytes(b"vad")
    exe = exe_dir / "whisper-cli.exe"
    exe.write_bytes(b"exe")
    monkeypatch.chdir(work)
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(exe)],
    )
    calls = []

    class FakePopen:
        def __init__(self, command, **kwargs):
            self.command = command
            self.cwd = kwargs.get("cwd")
            self.stdout = StringIO("")
            self.stderr = StringIO("")
            self.returncode = 0
            calls.append(self)
            stem = Path(command[command.index("-of") + 1])
            stem.with_suffix(".srt").write_text(_MINIMAL_SRT, encoding="utf-8")

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return self.returncode

    monkeypatch.setattr("whisper_transcribe.transcriber.subprocess.Popen", FakePopen)
    args = argparse.Namespace(
        input="audio.wav", output="out", format="srt", language=None,
        model="model.bin", translate=None, no_gpu=None, no_preprocess=True,
        whisper_cli=None, ffmpeg=None, backend="cpu", extra=None, timeout=0,
    )

    result = transcribe(args, overrides={"vad": {"model": "vad.bin"}})

    command = calls[0].command
    for flag in ("--model", "--vad-model", "-f", "-of"):
        assert Path(command[command.index(flag) + 1]).is_absolute()
    assert calls[0].cwd == str(exe_dir)
    assert Path(result).is_absolute()


@pytest.mark.serial
def test_concurrent_transcribe_runs_do_not_stop_each_other(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from whisper_transcribe.transcriber import TranscribeRunContext

    model = tmp_path / "model.bin"
    vad = tmp_path / "vad.bin"
    exe = tmp_path / "whisper-cli.exe"
    for path in (model, vad, exe):
        path.write_bytes(b"x")
    inputs = [tmp_path / "a.wav", tmp_path / "b.wav"]
    for path in inputs:
        path.write_bytes(b"RIFF")
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(exe)],
    )
    entered = threading.Barrier(3, timeout=2)
    release = threading.Event()

    def fake_run_one(
        exe_path, args, model_path, format_flag, vad_args, advanced_args,
        cli_params, audio_in, stem, output_path, context,
    ):
        entered.wait()
        assert release.wait(2)
        if context.stop_event.is_set():
            raise errors.TranscribeStopped("stopped")
        Path(output_path).write_text(_MINIMAL_SRT, encoding="utf-8")
        return output_path

    monkeypatch.setattr("whisper_transcribe.transcriber._run_one", fake_run_one)
    contexts = [TranscribeRunContext(), TranscribeRunContext()]
    outcomes = {}

    def run(index):
        args = SimpleNamespace(
            input=str(inputs[index]), output=str(tmp_path / f"out{index}"),
            format="srt", language=None, model=str(model), translate=None,
            no_gpu=None, no_preprocess=True, whisper_cli=None, ffmpeg=None,
            backend="cpu", extra=None, timeout=0, job_token=contexts[index].job_token,
        )
        try:
            outcomes[index] = transcribe(
                args,
                overrides={"vad": {"model": str(vad)}},
                context=contexts[index],
            )
        except Exception as exc:
            outcomes[index] = exc

    threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    entered.wait()
    contexts[0].request_stop()
    release.set()
    for thread in threads:
        thread.join(timeout=3)

    assert isinstance(outcomes[0], errors.TranscribeStopped)
    assert Path(outcomes[1]).is_file()


def test_auto_backend_falls_back_after_empty_stderr_loader_failure(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    input_path = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    vad = tmp_path / "vad.bin"
    gpu = tmp_path / "CppCuBlas" / "whisper-cli.exe"
    cpu = tmp_path / "Cpp" / "whisper-cli.exe"
    gpu.parent.mkdir()
    cpu.parent.mkdir()
    for path in (input_path, model, vad, gpu, cpu):
        path.write_bytes(b"x")
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(gpu), str(cpu)],
    )
    attempted = []

    def fake_run_one(
        exe_path, args, model_path, format_flag, vad_args, advanced_args,
        cli_params, audio_in, stem, output_path, context,
    ):
        attempted.append(exe_path)
        if exe_path == str(gpu):
            failure = errors.TranscribeFailed("loader failure")
            failure.stderr = ""
            raise failure
        Path(output_path).write_text(_MINIMAL_SRT, encoding="utf-8")
        return output_path

    monkeypatch.setattr("whisper_transcribe.transcriber._run_one", fake_run_one)
    args = SimpleNamespace(
        input=str(input_path), output=str(tmp_path / "out"), format="srt",
        language=None, model=str(model), translate=None, no_gpu=None,
        no_preprocess=True, whisper_cli=None, ffmpeg=None, backend="auto",
        extra=None, timeout=0, job_token=None,
    )

    result = transcribe(args, overrides={"vad": {"model": str(vad)}})

    assert attempted == [str(gpu), str(cpu)]
    assert Path(result).is_file()


# ---------------------------------------------------------------------------
# 后端回退：这一组用例**不** monkeypatch `_run_one`，只替换 Popen。
# 唯一原有的回退用例把 `_run_one` 整个换掉，于是「能不能走到回退循环」从未被测过
# —— 真实 `_run_one` 曾在非零退出时抛 TypeError 穿透整个 transcribe()。
# ---------------------------------------------------------------------------
_CUDA_STARTUP_BANNER = (
    "whisper_init_from_file_with_params_no_state: loading model\n"
    "ggml_cuda_init: GGML_CUDA_FORCE_MMQ:    no\n"
    "ggml_cuda_init: found 1 CUDA devices:\n"
    "  Device 0: NVIDIA GeForce RTX 4070, compute capability 8.9\n"
)


def _whisper_backend_fixture(tmp_path):
    """建出 GPU/CPU 两个候选可执行、输入音频、模型与 VAD 模型。"""
    input_path = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    vad = tmp_path / "vad.bin"
    gpu = tmp_path / "CppCuBlas" / "whisper-cli.exe"
    cpu = tmp_path / "Cpp" / "whisper-cli.exe"
    gpu.parent.mkdir()
    cpu.parent.mkdir()
    for path in (input_path, model, vad, gpu, cpu):
        path.write_bytes(b"x")
    return input_path, model, vad, gpu, cpu


def _whisper_backend_args(tmp_path, input_path, model, **overrides):
    from types import SimpleNamespace

    values = dict(
        input=str(input_path), output=str(tmp_path / "out"), format="srt",
        language=None, model=str(model), translate=None, no_gpu=None,
        no_preprocess=True, whisper_cli=None, ffmpeg=None, backend="auto",
        extra=None, timeout=0, job_token=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _fake_whisper_popen(script, attempted):
    """whisper-cli 的 Popen 替身。

    ``script`` 把 exe 路径映射到 ``(退出码, stderr 文本, 是否产出输出文件)``。
    """

    class FakePopen:
        def __init__(self, command, **kwargs):
            exe = command[0]
            attempted.append(exe)
            returncode, stderr_text, writes_output = script[exe]
            self.command = command
            self.stdout = StringIO("")
            self.stderr = StringIO(stderr_text)
            self.returncode = returncode
            if writes_output:
                stem = Path(command[command.index("-of") + 1])
                stem.with_suffix(".srt").write_text(_MINIMAL_SRT, encoding="utf-8")

        def wait(self, timeout=None):
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            pass

    return FakePopen


def test_nonzero_exit_stays_transcribe_failed_and_reaches_the_cpu_candidate(
    monkeypatch, tmp_path
):
    """非零退出必须是 TranscribeFailed，且 CPU 候选真的被尝试。"""
    input_path, model, vad, gpu, cpu = _whisper_backend_fixture(tmp_path)
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(gpu), str(cpu)],
    )
    attempted = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen(
            {
                str(gpu): (
                    3,
                    _CUDA_STARTUP_BANNER
                    + "ggml_cuda_init: failed to initialize CUDA: out of memory\n",
                    False,
                ),
                str(cpu): (0, "", True),
            },
            attempted,
        ),
    )

    result = transcribe(
        _whisper_backend_args(tmp_path, input_path, model),
        overrides={"vad": {"model": str(vad)}},
    )

    assert attempted == [str(gpu), str(cpu)]
    assert Path(result).is_file()


def test_run_one_carries_the_stderr_tail_on_a_nonzero_exit(monkeypatch, tmp_path):
    """诊断信息不能丢：``.stderr`` 是回退判据的输入。"""
    from whisper_transcribe.transcriber import _run_one

    exe = tmp_path / "whisper-cli.exe"
    audio = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    for path in (exe, audio, model):
        path.write_bytes(b"x")
    stem = tmp_path / "out"
    attempted = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen(
            {str(exe): (7, "error: failed to load model file\n", False)}, attempted
        ),
    )

    with pytest.raises(errors.TranscribeFailed) as excinfo:
        _run_one(
            str(exe),
            _whisper_backend_args(tmp_path, audio, model),
            str(model), "-osrt", [], [], {},
            str(audio), str(stem), str(stem.with_suffix(".srt")),
        )

    assert excinfo.value.stderr == "error: failed to load model file\n"
    assert "failed to load model file" in str(excinfo.value)


def test_silent_missing_output_falls_back_to_the_next_candidate(
    monkeypatch, tmp_path
):
    """退出 0 却没产出：显存分配静默失败的典型形态，必须回退。

    用例名不含 gpu/cuda 字样是刻意的——失败消息里带着 ``tmp_path``，名字里出现
    关键词会让「消息含 GPU 关键词」这个判据凭测试名侥幸成立。
    """
    input_path, model, vad, gpu, cpu = _whisper_backend_fixture(tmp_path)
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(gpu), str(cpu)],
    )
    attempted = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen(
            {
                str(gpu): (0, _CUDA_STARTUP_BANNER, False),
                str(cpu): (0, "", True),
            },
            attempted,
        ),
    )

    result = transcribe(
        _whisper_backend_args(tmp_path, input_path, model),
        overrides={"vad": {"model": str(vad)}},
    )

    assert attempted == [str(gpu), str(cpu)]
    assert Path(result).is_file()


def test_non_gpu_failure_does_not_waste_a_full_cpu_run(monkeypatch, tmp_path):
    """CUDA 构建的启动横幅不是故障证据：非 GPU 失败不得再跑一轮 CPU。"""
    input_path, model, vad, gpu, cpu = _whisper_backend_fixture(tmp_path)
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(gpu), str(cpu)],
    )
    attempted = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen(
            {
                str(gpu): (
                    1,
                    _CUDA_STARTUP_BANNER + "error: failed to open the audio file\n",
                    False,
                ),
                str(cpu): (0, "", True),
            },
            attempted,
        ),
    )

    with pytest.raises(errors.TranscribeFailed):
        transcribe(
            _whisper_backend_args(tmp_path, input_path, model),
            overrides={"vad": {"model": str(vad)}},
        )

    assert attempted == [str(gpu)]


def test_looks_like_gpu_failure_ignores_the_cuda_startup_banner():
    from whisper_transcribe.transcriber import (
        _lacks_error_evidence,
        _looks_like_gpu_failure,
    )

    assert not _looks_like_gpu_failure(
        _CUDA_STARTUP_BANNER + "error: failed to open the audio file\n"
    )
    assert _looks_like_gpu_failure(
        _CUDA_STARTUP_BANNER + "cudaMalloc failed: out of memory\n"
    )
    # 只有横幅、没有报错行 = 查不出原因，必须给下一候选一次机会。
    assert _lacks_error_evidence(_CUDA_STARTUP_BANNER)
    assert _lacks_error_evidence("")
    assert not _lacks_error_evidence("error: failed to open the audio file\n")


def test_extra_args_keep_windows_backslashes():
    """``--extra`` 透传的 Windows 路径不得被 POSIX 转义规则吃掉反斜杠。"""
    from whisper_transcribe.transcriber import _split_extra_args

    assert _split_extra_args(r"-fp C:\Windows\Fonts\arial.ttf", posix=False) == [
        "-fp", r"C:\Windows\Fonts\arial.ttf",
    ]
    assert _split_extra_args(r'--grammar "D:\g dir\rules.gbnf"', posix=False) == [
        "--grammar", r"D:\g dir\rules.gbnf",
    ]
    # 正向对照：不含路径的普通参数在两种模式下拆分结果一致；POSIX 平台仍走
    # POSIX 语义（反斜杠是转义符）。
    assert _split_extra_args("-t 8", posix=False) == ["-t", "8"]
    assert _split_extra_args("-t 8", posix=True) == ["-t", "8"]
    assert _split_extra_args(r"-fp C:\Windows\a.ttf", posix=True) == [
        "-fp", "C:Windowsa.ttf",
    ]
    assert _split_extra_args("", posix=False) == []


@pytest.mark.parametrize("retry_success", [True, False])
@pytest.mark.parametrize("missing_output", [True, False])
def test_vad_zero_retries_same_backend_without_vad(
    monkeypatch, tmp_path, retry_success, missing_output
):
    input_path, model, vad, gpu, cpu = _whisper_backend_fixture(tmp_path)
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_a, **_kw: [str(gpu), str(cpu)],
    )
    commands = []
    attempted = []

    def popen(command, **kwargs):
        commands.append(command)
        first = len(commands) == 1
        # 诊断在超过 deque 容量的日志之前，也必须被保留。
        stderr = (_CUDA_STARTUP_BANNER
                  + "Final speech segments after filtering: 0\n"
                  + "timing information\n" * 2100) if first else ""
        process = _fake_whisper_popen(
            {str(gpu): (0, stderr, not first and retry_success)}, attempted
        )(command, **kwargs)
        if first and not missing_output:
            Path(command[command.index("-of") + 1]).with_suffix(".srt").write_text("")
        return process

    monkeypatch.setattr("whisper_transcribe.transcriber.subprocess.Popen", popen)
    args = _whisper_backend_args(tmp_path, input_path, model)
    if retry_success:
        assert Path(transcribe(args, overrides={"vad": {"model": str(vad)}})).is_file()
    else:
        with pytest.raises(errors.VadNoSpeech, match="关闭 VAD 重试仍失败"):
            transcribe(args, overrides={"vad": {"model": str(vad)}})
    assert attempted == [str(gpu), str(gpu)]
    assert "--vad" in commands[0]
    assert "--vad" not in commands[1]
    assert "--vad-model" not in commands[1]


@pytest.mark.parametrize("code", [3221225781, -1073741515])
def test_whisper_missing_dll_has_actionable_diagnostic(monkeypatch, tmp_path, code):
    from whisper_transcribe.transcriber import _run_one

    audio, model, vad, gpu, cpu = _whisper_backend_fixture(tmp_path)
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen({str(cpu): (code, "", False)}, []),
    )
    with pytest.raises(errors.TranscribeFailed, match="0xC0000135.*缺少依赖 DLL"):
        _run_one(str(cpu), _whisper_backend_args(tmp_path, audio, model),
                 str(model), "-osrt", [], [], {}, str(audio),
                 str(tmp_path / "out"), str(tmp_path / "out.srt"))


def test_run_one_passes_a_windows_extra_path_through_intact(monkeypatch, tmp_path):
    """端到端：Windows 上 ``--extra`` 里的路径必须原样出现在 whisper-cli 命令里。"""
    from whisper_transcribe import transcriber as _transcriber
    from whisper_transcribe.transcriber import _run_one

    exe = tmp_path / "whisper-cli.exe"
    audio = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    for path in (exe, audio, model):
        path.write_bytes(b"x")
    stem = tmp_path / "out"
    attempted = []
    popen_cls = _fake_whisper_popen({str(exe): (0, "", True)}, attempted)
    captured = {}

    class CapturingPopen(popen_cls):
        def __init__(self, command, **kwargs):
            captured["command"] = list(command)
            super().__init__(command, **kwargs)

    monkeypatch.setattr("whisper_transcribe.transcriber.subprocess.Popen", CapturingPopen)
    monkeypatch.setattr(_transcriber.os, "name", "nt")

    args = _whisper_backend_args(
        tmp_path, audio, model, extra=r"-fp C:\Windows\Fonts\arial.ttf"
    )
    _run_one(
        str(exe), args, str(model), "-osrt", [], [], {},
        str(audio), str(stem), str(stem.with_suffix(".srt")),
    )

    assert r"C:\Windows\Fonts\arial.ttf" in captured["command"]


def test_run_one_refuses_to_launch_when_stop_was_requested_first(monkeypatch, tmp_path):
    """ffmpeg→whisper 交接窗口里的停止必须立即生效，不得再拉起子进程。"""
    from whisper_transcribe.transcriber import TranscribeRunContext, _run_one

    exe = tmp_path / "whisper-cli.exe"
    audio = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    for path in (exe, audio, model):
        path.write_bytes(b"x")
    stem = tmp_path / "out"
    attempted = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen({str(exe): (0, "", True)}, attempted),
    )
    args = _whisper_backend_args(tmp_path, audio, model)

    context = TranscribeRunContext()
    context.request_stop()  # 此时 _process 为 None，只置了 stop_event
    with pytest.raises(errors.TranscribeStopped):
        _run_one(
            str(exe), args, str(model), "-osrt", [], [], {},
            str(audio), str(stem), str(stem.with_suffix(".srt")), context,
        )
    assert attempted == []

    # 正向对照：没请求停止时照常启动并成功。
    assert _run_one(
        str(exe), args, str(model), "-osrt", [], [], {},
        str(audio), str(stem), str(stem.with_suffix(".srt")),
        TranscribeRunContext(),
    ) == str(stem.with_suffix(".srt"))
    assert attempted == [str(exe)]


def test_set_process_kills_a_process_registered_after_stop_was_requested():
    """``request_stop`` 与 ``set_process`` 的竞态：后登记的进程也要被杀掉。"""
    from whisper_transcribe.transcriber import TranscribeRunContext

    class FakeProc:
        def __init__(self):
            self.killed = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    context = TranscribeRunContext()
    context.request_stop()
    late = FakeProc()
    context.set_process(late)
    assert late.killed

    # 正向对照：没请求停止时不得误杀。
    fresh = TranscribeRunContext()
    normal = FakeProc()
    fresh.set_process(normal)
    assert not normal.killed


def test_no_gpu_forces_cpu_candidates_even_with_cuda_env_backend(
    monkeypatch, tmp_path
):
    """``WHISPER_BACKEND=cuda`` 不得把 ``no_gpu`` 推出的 cpu 顶回去。"""
    input_path, model, vad, _gpu, cpu = _whisper_backend_fixture(tmp_path)
    monkeypatch.setenv("WHISPER_BACKEND", "cuda")
    recorded = {}

    def fake_resolve(explicit=None, backend="auto", **kwargs):
        recorded["backend"] = backend
        recorded["kwargs"] = kwargs
        return [str(cpu)]

    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables", fake_resolve
    )
    attempted = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen({str(cpu): (0, "", True)}, attempted),
    )

    result = transcribe(
        _whisper_backend_args(tmp_path, input_path, model, no_gpu=True),
        overrides={"vad": {"model": str(vad)}},
    )

    assert recorded["backend"] == "cpu"
    assert recorded["kwargs"] == {"respect_env": False}
    assert attempted == [str(cpu)]
    assert Path(result).is_file()


def test_resolve_output_rejects_format_extension_mismatch(tmp_path):
    class Args:
        input = str(tmp_path / "audio.wav")
        output = str(tmp_path / "out.srt")
        format = "vtt"

    with pytest.raises(errors.WhisperTranscribeError):
        _resolve_output(Args(), "srt")


def test_vad_args_disabled_when_enabled_false():
    assert _build_vad_args({"enabled": False}) == []


def test_final_whisper_cli_vad_argument_preserves_explicit_duration(
    monkeypatch, tmp_path
):
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"vad")
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_vad_model",
        lambda *_args: str(vad_model),
    )

    command = _build_vad_args({
        **DEFAULT_VAD,
        "max_speech_duration_s": 99.0,
    })

    index = command.index("--vad-max-speech-duration-s")
    assert float(command[index + 1]) == 99.0


def test_cli_unknown_error_maps_to_exit_other(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("whisper_transcribe.cli.transcribe", fail)
    from whisper_transcribe.cli import main

    assert main(["--input", "a.wav"]) == errors.EXIT_OTHER


def test_whisper_cli_uses_immutable_job_parameter_snapshot(
    monkeypatch, tmp_path
):
    from whisper_transcribe.cli import main

    params_file = tmp_path / "job-params.json"
    params_file.write_text(json.dumps({
        "vad": {"max_speech_duration_s": 4.5},
        "whisper_cli": {"threads": 9, "max_context": -1},
    }), encoding="utf-8")
    captured = {}

    def fake_transcribe(args, overrides=None):
        captured["overrides"] = overrides
        return "output.srt"

    monkeypatch.setattr("whisper_transcribe.cli.transcribe", fake_transcribe)

    assert main([
        "--input", "audio.wav", "--params-file", str(params_file)
    ]) == errors.EXIT_OK
    assert captured["overrides"]["vad"]["max_speech_duration_s"] == 4.5
    assert captured["overrides"]["whisper_cli"]["threads"] == 9
    assert captured["overrides"]["whisper_cli"]["max_context"] == -1


def test_transcribe_rejects_detect_language(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "whisper_transcribe.config.load_params",
        lambda: load_params({"whisper_transcribe": {"whisper_cli": {"detect_language": True}}}),
    )
    from types import SimpleNamespace

    args = SimpleNamespace(
        input="a.wav", output="", format=None, language=None, model=None,
        translate=None, no_gpu=None, whisper_cli=None, ffmpeg=None,
        backend="auto", no_preprocess=True, extra="", timeout=0,
    )
    with pytest.raises(errors.WhisperTranscribeError):
        transcribe(args)



def test_deferred_whisper_translation_is_cancelled_when_automation_is_disabled(
    translation_with_producers, monkeypatch
):
    window = translation_with_producers
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(False)
    window.translation_controller._whisper_batch_translate_pending = True
    calls = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda: calls.append(True))

    window.translation_controller._start_deferred_whisper_batch_translation()

    assert window.translation_controller._whisper_batch_translate_pending is False
    assert calls == []


@pytest.mark.parametrize("text, expected", [
    ("Uncle", "(SB737)"),
    ("(SB737)Uncle", "(SB737)Uncle"),
    ("SB737Uncle", "SB737Uncle"),
])
def test_post_replacement_does_not_duplicate_existing_target_identifier(text, expected):
    result, hits = apply_post_replacements(
        text,
        [Rule(source="Uncle", target="(SB737)")],
    )

    assert result == expected
    assert len(hits) == (1 if text == "Uncle" else 0)


def test_post_replacement_preserves_subsequent_different_rules():
    result, _ = apply_post_replacements(
        "Uncle Bob",
        [
            Rule(source="Uncle", target="(SB737)"),
            Rule(source="Bob", target="Robert"),
        ],
    )

    assert result == "(SB737) Robert"


class _FakeResponse:
    headers = {}

    def __init__(self, body: dict, status_code: int = 200):
        self._body = body
        self.status_code = status_code
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def post(self, url, json, headers, timeout):
        self.payloads.append(json.copy())
        return self.responses.pop(0)


def test_api_settings_reasoning_effort_supports_none(qtbot):
    config = APIConfig(try_reasoning_effort=True, reasoning_effort="none")
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)

    assert [
        form.reasoning_effort_combo.itemText(index)
        for index in range(form.reasoning_effort_combo.count())
    ] == ["none", "low", "medium", "high"]
    assert form.reasoning_effort_combo.currentText() == "none"


def test_llm_unsupported_none_reasoning_effort_downgrades_to_omitted():
    responses = [
        _FakeResponse(
            {
                "error": {
                    "message": "Unsupported value: 'none'",
                    "param": "reasoning_effort",
                }
            },
            400,
        ),
        _FakeResponse(
            {
                "choices": [
                    {"message": {"content": "translated"}, "finish_reason": "stop"}
                ]
            }
        ),
    ]
    client = LLMClient(
        APIConfig(
            base_url="https://example.test/v1",
            model="test-model",
            force_json=False,
            try_reasoning_effort=True,
            reasoning_effort="none",
        )
    )
    session = _FakeSession(responses)
    client._session = session

    result = client.chat("system", "user", RequestOptions(max_retries=1))

    assert result == "translated"
    assert session.payloads[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in session.payloads[1]


def test_llm_schema_then_reasoning_downgrade_payload_order():
    schema = {
        "type": "object",
        "properties": {"tsl": {"type": "array", "items": {"type": "object"}}},
        "required": ["tsl"],
    }
    responses = [
        _FakeResponse({"choices": [{"message": {"content": json.dumps(schema)}, "finish_reason": "stop"}]}),
        _FakeResponse({"choices": [{"message": {"content": None, "reasoning_content": "thinking"}, "finish_reason": "length"}]}),
        _FakeResponse({"choices": [{"message": {"content": '{"tsl": []}'}, "finish_reason": "stop"}]}),
    ]
    config = APIConfig(
        base_url="https://example.test/v1",
        model="test-model",
        try_schema_in_compatible=True,
        try_reasoning_effort=True,
    )
    client = LLMClient(config)
    session = _FakeSession(responses)
    client._session = session

    result = client.chat("system", "user", RequestOptions(max_retries=1, json_schema=schema))

    assert result == '{"tsl": []}'
    assert [payload["response_format"]["type"] for payload in session.payloads] == [
        "json_schema", "json_object", "json_object",
    ]
    assert "reasoning_effort" in session.payloads[0]
    assert "reasoning_effort" in session.payloads[1]
    assert "reasoning_effort" not in session.payloads[2]


def test_llm_generic_upstream_400_downgrades_structured_output():
    """Zen may mask an unsupported json_schema as a generic upstream 400."""
    schema = {"type": "object", "properties": {"tsl": {"type": "array"}}, "required": ["tsl"]}
    responses = [
        _FakeResponse({"error": {"message": "Error from provider (Console): Upstream request failed"}}, 400),
        _FakeResponse({"choices": [{"message": {"content": '{"tsl": []}'}, "finish_reason": "stop"}]}),
    ]
    client = LLMClient(
        APIConfig(base_url="https://example.test/v1", model="test-model", try_schema_in_compatible=True)
    )
    session = _FakeSession(responses)
    client._session = session

    result = client.chat("system", "user", RequestOptions(max_retries=1, json_schema=schema))

    assert result == '{"tsl": []}'
    assert [payload.get("response_format", {}).get("type") for payload in session.payloads] == [
        "json_schema", "json_object",
    ]


def test_llm_length_empty_content_reports_finish_reason():
    response = _FakeResponse({"choices": [{"message": {"content": None}, "finish_reason": "length"}]})
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = _FakeSession([response])

    with pytest.raises(APIError, match="finish_reason=length"):
        client.chat("system", "user", RequestOptions(max_retries=1, force_json=False))


class _BlockingResponse(_FakeResponse):
    """记录自己有没有被关闭的假响应。"""

    def __init__(self, body: dict, status_code: int = 200):
        super().__init__(body, status_code)
        self.closed = False

    def close(self):
        self.closed = True


@pytest.mark.serial
def test_stopped_chat_closes_the_response_and_lets_the_request_thread_finish():
    """用户点「停止」后，飞行中的请求不得留下线程与未关闭的响应。

    旧实现直接抛 TranslationStoppedError 就走人：请求线程仍阻塞在 session.post
    上（默认 timeout 120s），随后到达的响应对象没有任何人 close()，
    并发批次反复启停会累积线程与 socket。
    """
    import threading as _threading

    started = _threading.Event()
    release = _threading.Event()
    response = _BlockingResponse(
        {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    )

    class _BlockingSession:
        def post(self, url, json, headers, timeout):
            started.set()
            release.wait(5)
            return response

        def close(self):
            pass

    def stop_checker():
        if not started.is_set():
            return False
        # 停止判定成立的同时放行请求：响应确实到达了，但已经没人要它。
        release.set()
        return True

    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = _BlockingSession()
    baseline_threads = _threading.active_count()

    with pytest.raises(TranslationStoppedError):
        client.chat(
            "system",
            "user",
            RequestOptions(max_retries=1, force_json=False, stop_checker=stop_checker),
        )

    deadline = time.time() + 5
    while time.time() < deadline and not response.closed:
        time.sleep(0.02)
    assert response.closed is True, "取消后到达的响应必须被关闭"

    while time.time() < deadline and _threading.active_count() > baseline_threads:
        time.sleep(0.02)
    assert _threading.active_count() <= baseline_threads, "请求线程不得被遗留"


def test_uncancelled_chat_returns_content_without_touching_the_response():
    """正向对照：没有停止时，请求照常返回，收尾逻辑不介入。"""
    response = _BlockingResponse(
        {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    )
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = _FakeSession([response])

    result = client.chat(
        "system",
        "user",
        RequestOptions(max_retries=1, force_json=False, stop_checker=lambda: False),
    )

    assert result == "ok"
    assert response.closed is False


def test_validator_normalizes_text_field_from_compatible_provider():
    result = validate(
        '{"tsl": [{"id": 1, "text": "译文一"}, {"id": 2, "txt": "译文二"}]}',
        [1, 2],
    )

    assert result.success is True
    assert result.data == {
        "translations": [
            {"id": 1, "translated_text": "译文一"},
            {"id": 2, "translated_text": "译文二"},
        ]
    }


def test_validator_rejects_conflicting_text_field_aliases():
    result = validate('{"tsl": [{"id": 1, "txt": "甲", "text": "乙"}]}', [1])

    assert result.success is False
    assert "甲" not in result.error
    assert "乙" not in result.error


def test_llm_response_summary_does_not_include_reasoning_or_content():
    summary = LLMClient._response_summary(
        {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {
                        "content": "final answer must stay private",
                        "reasoning_content": "private chain of thought",
                    },
                }
            ]
        },
        raw_length=123,
    )

    assert "private chain of thought" not in summary
    assert "final answer must stay private" not in summary
    assert "has_reasoning=True" in summary


def test_native_title_bar_colorref_uses_windows_order():
    assert _to_colorref("#112233") == 0x00332211


def test_native_title_bar_theme_connection_dies_with_the_widget(qtbot, monkeypatch):
    """全局主题通知器不能保留已经销毁的历史对话框连接。"""
    import gui.native_title_bar as title_bar_module
    import gui.fluent_theme as theme_module

    notifier = theme_module.ThemeChangeNotifier()
    monkeypatch.setattr(theme_module, "_notifier", notifier)
    baseline = notifier.receivers(notifier.theme_changed)
    reapplied = []
    monkeypatch.setattr(
        title_bar_module,
        "apply_native_title_bar_theme",
        lambda widget: reapplied.append(id(widget)),
    )
    widget = QWidget()

    title_bar_module.install_native_title_bar_sync(widget)
    assert notifier.receivers(notifier.theme_changed) == baseline + 1
    reapplied.clear()
    notifier.theme_changed.emit()
    target_id = id(widget)
    assert reapplied.count(target_id) == 1, "正向对照：存活窗口必须收到主题通知"

    widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    QApplication.processEvents()

    assert notifier.receivers(notifier.theme_changed) == baseline
    notifier.theme_changed.emit()
    assert reapplied.count(target_id) == 1, "窗口销毁后历史连接仍被调用"


def test_settings_page_categories_and_concise_card_descriptions(qtbot):
    """设置分类保持顺序；说明只补充必要约束，省略时隐藏说明标签。"""
    from qfluentwidgets import SettingCard, SettingCardGroup

    window = MainWindow()
    qtbot.addWidget(window)

    page = window.settings_page
    from gui.pages.settings_page import NAV_GROUPS

    assert [item.text() for item in page.navigation.items.values()] == [
        title for _, specs in NAV_GROUPS for _, title, _ in specs
    ]
    assert page.navigation.groups() == [
        "翻译", "语音转字幕", "在线视频与投稿", "应用",
    ]
    assert len(page.navigation.items) == 19

    assert page.findChild(QWidget, "translate").isAncestorOf(window.batch_thread_spin)
    assert page.findChild(QWidget, "translate").isAncestorOf(
        window.chk_low_cost_mode
    )
    assert window.chk_low_cost_mode.isChecked()
    assert not page.findChild(QWidget, "terms").isAncestorOf(
        window.btn_check_subtitles
    )
    assert page.findChild(QWidget, "postprocess").isAncestorOf(
        window.btn_check_subtitles
    )
    assert page.findChild(QWidget, "terms").isAncestorOf(window.btn_import_glossary)
    assert page.findChild(QWidget, "output").isAncestorOf(window.chk_translate_filename)

    translation_groups = page.findChild(QWidget, "translate").findChildren(SettingCardGroup)
    assert [group.titleLabel.text() for group in translation_groups] == [
        "语言", "分批与上下文", "请求", "重复字幕", "断点续译",
    ]
    resume = translation_groups[-1]
    assert resume.isAncestorOf(window.chk_translation_resume_enabled)
    assert resume.isAncestorOf(window.resume_config_change_combo)
    requests = translation_groups[2]
    for control in (window.batch_thread_spin, window.chk_force_json,
                    window.chk_auto_retry, window.chk_low_cost_mode):
        assert requests.isAncestorOf(control)
    chain, widget = [], window.source_lang_combo
    for _ in range(5000):
        chain.append(widget)
        widget = widget.nextInFocusChain()
        if widget is window.source_lang_combo:
            break
    visual_order = [
        window.source_lang_combo, window.target_lang_combo, window.batch_mode_combo,
        window.context_revision_combo, window.batch_thread_spin, window.chk_low_cost_mode,
        window.chk_skip_duplicate_subtitles, window.chk_translation_resume_enabled,
        window.resume_config_change_combo,
    ]
    positions = [chain.index(control) for control in visual_order]
    assert positions == sorted(positions), "Tab 顺序应与分组显示顺序一致"

    cards = page.findChildren(SettingCard)
    assert cards, "设置页一张卡都没有"
    low_cost_card = next(card for card in cards if card.titleLabel.text() == "低成本模式")
    assert low_cost_card.contentLabel.text() == (
        "本地小模型不建议开启"
    )
    # \u300c\u80cc\u666f\u6548\u679c\u300d\u300c\u7a97\u53e3\u80cc\u666f\u56fe\u7247\u300d\u7684\u8bf4\u660e\u540e\u9762\u4f1a\u8ffd\u52a0\u4e00\u884c\u52a8\u6001\u72b6\u6001\uff0c\u4e5f\u4e00\u5e76\u8ba1\u5165\u3002
    too_long = []
    for card in cards:
        description = card.contentLabel.text().strip()
        if not description:
            assert card.contentLabel.isHidden(), card.titleLabel.text()
        else:
            if len(re.findall(r"[\u3400-\u9fff]", description)) > 30:
                too_long.append((card.titleLabel.text(), description))
            assert description != card.titleLabel.text()
    assert too_long == []
    assert not hasattr(window, "chk_overlong_enabled")
    output_card = next(
        card for card in cards if card.titleLabel.text() == "按源文件名建子目录"
    )
    assert output_card.contentLabel.text() == (
        "批量与自动导出时，译文与同名视频放入子目录"
    )


def test_transcribe_tab_hosts_settings_subpages_moved_out_of_that_page(qtbot):
    """参数子页只在设置页出现，两个任务工作区保持并列可达。

    控件没有换主人：`serialize_settings` 仍然读得到它们，写回的还是
    whisper_transcribe 那个节点——这是这次搬家唯一不能碰的东西。
    """
    from gui.pages.whisper_transcribe_page import SETTINGS_SUBPAGE_KEYS

    window = MainWindow()
    qtbot.addWidget(window)

    from gui.pages.settings_page import SPEECH_SUBPAGE_ROUTES

    settings = window.settings_page
    page = window.whisper_transcribe_page

    assert set(SPEECH_SUBPAGE_ROUTES.values()) == set(SETTINGS_SUBPAGE_KEYS)
    for route, key in SPEECH_SUBPAGE_ROUTES.items():
        container = settings.findChild(QWidget, route)
        assert container.isAncestorOf(page._subpages[key])
        assert page._subpages[key].objectName() != route
    assert list(page.sub_navigation.items) == ["task", "text-task"]
    assert not page.sub_navigation.isHidden()
    assert page.subpage_stack.count() == 2

    page._advanced_cli_widgets["threads"].setValue(7)
    page.model_edit.setText("moved.bin")
    data = page.serialize_settings()

    assert data["whisper_cli"]["threads"] == 7
    assert data["whisper_cli"]["model"] == "moved.bin"

    page._restore_advanced_defaults()
    assert page._advanced_cli_widgets["threads"].value() == DEFAULT_WHISPER_CLI["threads"]


def test_transcribe_settings_tab_hosts_save_button_and_persists_changes(
    isolated_main_window,
):
    window = isolated_main_window
    from gui.pages.settings_page import SPEECH_ROUTES

    settings = window.settings_page
    page = window.whisper_transcribe_page

    assert settings.isAncestorOf(page.save_btn)
    for route in SPEECH_ROUTES:
        settings.show_route(route)
        assert not page.save_btn.isHidden()
    settings.show_route("api")
    assert page.save_btn.isHidden()

    page.vad_threshold_spin.setValue(0.73)
    backend = page.speech_backend_settings
    backend.format_combo.setCurrentIndex(backend.format_combo.findData("vtt"))
    backend.max_tokens_spin.setValue(1024)
    page.save_btn.click()

    stored = UserSettingsStore().load()
    assert stored["whisper_transcribe"]["vad"]["threshold"] == 0.73
    assert stored["speech_backends"]["selected_engine"] == "whisper_cpp"
    assert stored["speech_backends"]["qwen3_asr"]["output_format"] == "vtt"
    assert stored["speech_backends"]["qwen3_asr"]["max_new_tokens"] == 1024
    window._load_ui_settings()
    assert backend.format_combo.currentData() == "vtt"
    assert backend.max_tokens_spin.value() == 1024


def test_low_cost_and_compact_prompt_false_values_roundtrip_through_settings(
    isolated_main_window, tmp_path
):
    window = isolated_main_window
    window.chk_low_cost_mode.setChecked(False)
    window.chk_bili_compact_recommendation_prompt.setChecked(False)

    window._save_ui_settings()

    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    stored = window._settings_store.load()
    assert snapshot == stored
    assert snapshot["low_cost_mode"] is False
    assert snapshot["bili_recommendations"]["compact_prompt"] is False

    window.chk_low_cost_mode.setChecked(True)
    window.chk_bili_compact_recommendation_prompt.setChecked(True)
    window._load_ui_settings()

    assert window.chk_low_cost_mode.isChecked() is False
    assert window.chk_bili_compact_recommendation_prompt.isChecked() is False


def test_account_tab_hosts_the_two_credential_cards_moved_out_of_their_pages(qtbot):
    """Cookie/POT、B 站凭据和投稿分区刷新只在设置页出现一次。

    两张卡仍由在线视频页 / 统一投稿页构造（信号和状态标签挂在页面对象上），设置页把
    它们接过来分别显示，卡片不能同时留在工作区里。
    """
    from qfluentwidgets import SettingCard

    window = MainWindow()
    qtbot.addWidget(window)

    settings = window.settings_page
    auth_card = window.online_video_page.auth_card
    account_card = window.bili_upload_page.account_card

    for key, card in (("online-download", auth_card), ("bili-account", account_card)):
        assert settings.findChild(QWidget, key).isAncestorOf(card)
        assert not card.isHidden()
    assert account_card.isAncestorOf(window.bili_upload_page.category_refresh_button)
    assert not window.online_video_page.isAncestorOf(auth_card)
    assert not window.bili_upload_page.isAncestorOf(account_card)

    # 模板与标签组同样由设置页接管，投稿页只留跳转按钮。
    templates = window.bili_upload_page.templates_form
    assert settings.findChild(QWidget, "bili-templates").isAncestorOf(templates)
    assert not templates.isHidden()
    assert not window.bili_upload_page.isAncestorOf(templates)
    window.bili_upload_page.template_settings_button.click()
    assert window.stackedWidget.currentWidget() is settings
    assert settings.stack.currentWidget() is settings.findChild(QWidget, "bili-templates")

    compact_prompt = window.chk_bili_compact_recommendation_prompt
    assert settings.findChild(QWidget, "bili-recommend").isAncestorOf(compact_prompt)
    assert compact_prompt.isChecked()
    compact_card = next(
        card
        for card in window.settings_page.findChildren(SettingCard)
        if card.titleLabel.text() == "压缩推荐系统提示词"
    )
    assert compact_card.contentLabel.text() == (
        "小模型可关闭以使用完整约束"
    )

    compact_prompt.setChecked(False)
    assert window.bili_upload_page._compact_recommendation_prompt is False
    compact_prompt.setChecked(True)
    assert window.bili_upload_page._compact_recommendation_prompt is True


def test_split_limit_suffix_follows_split_mode(qtbot):
    """「每次请求的上限」不带单位时，25 既可能是条也可能是 token。"""
    from gui.pages.settings_page import SettingsPage

    class RequestSettingsHost(QWidget):
        _make_editable_combo = MainWindow._make_editable_combo
        _on_batch_mode_changed = MainWindow._on_batch_mode_changed

    window = RequestSettingsHost()
    qtbot.addWidget(window)
    settings = SettingsPage(window)
    # Build the real request controls and their suffix connection, without the
    # other settings categories or application workspaces.
    settings._build_translate_tab(window, "translate").setParent(settings)

    for index, suffix in enumerate((" tokens", " 字符", " 条")):
        window.batch_mode_combo.setCurrentIndex(index)
        assert window.batch_limit_spin.suffix() == suffix


def test_preview_appearance_changes_row_height_only(qtbot):
    """行高/字号只动预览表；导出用的后处理设置一个都不许跟着变。"""
    window = MainWindow()
    qtbot.addWidget(window)

    before = window.translation_controller._post_process_settings()
    window.preview_density_combo.setCurrentIndex(2)  # 宽松 = 5 行
    window.preview_font_spin.setValue(18)
    tall = window.workspace_page.preview_table.subtitle_delegate.rowHeight

    window.preview_density_combo.setCurrentIndex(0)  # 紧凑 = 2 行
    short = window.workspace_page.preview_table.subtitle_delegate.rowHeight

    assert short < tall
    assert window.workspace_page.preview_table.verticalHeader().defaultSectionSize() == short
    assert window.translation_controller._post_process_settings() == before


def test_preview_appearance_flyout_and_settings_page_stay_in_sync(qtbot):
    """预览区浮出面板和设置页外观分栏是同一份设置的两个入口。"""
    window = MainWindow()
    qtbot.addWidget(window)

    flyout = window.workspace_page.preview_appearance_flyout
    flyout.density_combo.setCurrentIndex(0)
    flyout.font_spin.setValue(16)
    assert window.preview_density_combo.currentData() == 2
    assert window.preview_font_spin.value() == 16

    window.preview_density_combo.setCurrentIndex(2)
    assert flyout.density_combo.currentData() == 5


def test_preview_appearance_roundtrips_through_settings(qtbot, isolated_persistent_storage):
    window = None
    try:
        window = MainWindow()
        qtbot.addWidget(window)
        window.preview_density_combo.setCurrentIndex(0)
        window.preview_font_spin.setValue(15)
        window._save_ui_settings()

        data = UserSettingsStore().load()
        assert data["preview_visible_lines"] == 2
        assert data["preview_font_size"] == 15
    finally:
        del window


def test_workspace_splitter_lets_the_preview_area_shrink(qtbot):
    """预览区高度靠拖手柄改，行高不变、放不下的行直接由表格滚动条截断。"""
    from PyQt5.QtWidgets import QSplitter

    window = MainWindow()
    qtbot.addWidget(window)

    splitter = window.workspace_page.workspace_splitter
    assert isinstance(splitter, QSplitter)
    assert splitter.count() == 2
    assert splitter.childrenCollapsible() is False
    # 表格的最小高度必须小于默认行高的几倍，否则手柄拖两下就顶死。
    assert window.workspace_page.preview_table.minimumHeight() < 240


def test_ui_settings_roundtrip(qtbot, isolated_persistent_storage):
    window = None
    try:
        window = MainWindow()
        qtbot.addWidget(window)

        window._save_ui_settings()

        data = UserSettingsStore().load()
        assert isinstance(data, dict)
        assert "window_geometry" not in data
        assert "input" not in data["whisper_transcribe"]
        assert not {"api_key", "base_url", "backup_api_key", "backup_base_url"} & set(data)
        assert "theme" in data
        assert data["theme"] in ("auto", "light", "dark")
        assert data.get("context_revision") == "force_all"
        assert data["remove_terminal_period"] is True
        assert data["whisper_transcribe"]["srt_postprocess"]["remove_punctuation_only_cues"] is True
        assert data["whisper_transcribe"]["srt_postprocess"]["remove_trailing_period"] is DEFAULT_SRT_POSTPROCESS["remove_trailing_period"]
        assert data["whisper_transcribe"]["auto_translate_results"] is True
    finally:
        del window


@pytest.mark.serial
def test_translate_worker_signals(qtbot, monkeypatch, tmp_path):
    srt_path = tmp_path / "minimal.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    def fake_chat(self, system_prompt, user_prompt, options=None):
        match = re.search(r"\{.*\}", user_prompt, re.DOTALL)
        if not match:
            return json.dumps({"tsl": []})
        payload = json.loads(match.group(0))
        subs = payload.get("subtitles_to_translate", [])
        return json.dumps(
            {"tsl": [{"id": s["id"], "txt": f"译文{s['id']}"} for s in subs]},
            ensure_ascii=False,
        )

    monkeypatch.setattr("core.llm.client.LLMClient.check_connection", lambda self, timeout=10: None)
    monkeypatch.setattr("core.llm.client.LLMClient.chat", fake_chat)

    api_config = APIConfig(
        provider="OpenAI-Compatible",
        base_url="http://localhost/v1",
        model="test",
    )
    translate_config = TranslateConfig(
        use_glossary=False,
        use_proper_nouns=False,
        max_retries=1,
        context_revision=CTX_REVISION_DISABLED,
    )

    # worker 收的是冻结的内存快照，不再自己去解析磁盘 SRT。
    worker = TranslateWorker(
        task_input=TranslationInput.from_subtitles(
            str(srt_path), parse(str(srt_path))
        ),
        api_config=api_config,
        translate_config=translate_config,
    )

    errors: list[str] = []
    worker.error_signal.connect(errors.append)

    with qtbot.waitSignal(worker.finished_signal, timeout=15000) as blocker:
        worker.start()

    assert errors == []
    assert blocker.args[1] is False
    translations = blocker.args[0]
    assert set(translations.keys()) == {1, 2}

    worker.wait(2000)


def test_api_form_status_color_follows_theme(qtbot, monkeypatch):
    """主题切换后模型拉取状态的颜色应按当前主题重算，避免 stale。"""
    monkeypatch.setattr(
        "core.llm.client.LLMClient.list_models", lambda self, timeout=10: []
    )

    # 浅色主题下设置 error 状态
    monkeypatch.setattr("qfluentwidgets.isDarkTheme", lambda: False, raising=False)
    form = ApiSettingsForm(config=APIConfig.load())
    qtbot.addWidget(form)
    picker = form.model_picker
    picker._set_status("err", "error")
    assert "#d9534f" in picker.status_label.styleSheet()

    # 切到深色主题，触发主题刷新回调
    monkeypatch.setattr("qfluentwidgets.isDarkTheme", lambda: True, raising=False)
    form.refresh_theme_colors()
    assert "#ff6b6b" in picker.status_label.styleSheet()
    # 文本不应被改写
    assert picker.status_label.text() == "err"

    form.close()


def test_local_qss_covers_native_theme_controls():
    required_selectors = [
        "QDialog, QMessageBox",
        "QMenu",
        "QGroupBox",
        "QTabWidget::pane",
        "QTabBar::tab",
        "QListWidget, .QTableView, QTableWidget, QPlainTextEdit",
        "QPlainTextEdit:read-only",
        "QTextEdit:read-only",
        "QTableWidget QLineEdit",
        "QTableCornerButton::section",
        "gridline-color",
    ]
    for qss in (LIGHT_QSS, DARK_QSS):
        for selector in required_selectors:
            assert selector in qss


def test_local_qss_covers_plain_table_view():
    """裸 QTableView 必须被兜底 QSS 罩住，且不能连带罩住 Fluent TableView。

    「检查字幕与人名」窗口用的是裸 QTableView（不是 QTableWidget）。规则里只写
    QTableWidget 时它一条都吃不到，深色主题下表体是白底黑字——表头和滚动条另有
    按类型写的规则，所以坏掉的只有表体这一块，很容易被看成「窗口没适配」。

    带点的 `.QTableView` 是 Qt 的类选择器，只命中类名恰好是 QTableView 的实例；
    不带点会把 qfluentwidgets 的 TableView（SubtitlePreviewTable）也罩进去，
    把它自带的 Fluent 边框和选中色顶掉。
    """
    for qss in (LIGHT_QSS, DARK_QSS):
        for selector in (
            ".QTableView, QTableWidget, QPlainTextEdit",
            ".QTableView::item",
            ".QTableView::item:selected",
        ):
            assert selector in qss
        # 不带点的裸 QTableView 类型选择器只允许出现在带 objectName 的例外规则里。
        # 只看真正的选择器行（以 , 或 { 收尾），注释里提到类名不算。
        for line in qss.splitlines():
            stripped = line.strip()
            if not stripped.endswith((",", "{")):
                continue
            if stripped.startswith("QTableView") and not stripped.startswith(
                "QTableView#"
            ):
                raise AssertionError(f"通配 QTableView 选择器会波及 Fluent TableView: {stripped}")


def test_tooltip_qss_stays_theme_agnostic():
    """QToolTip 没有 parent，拿不到窗口级 QSS，所以留在 app 级静态样式表里。

    它必须只引用 palette()：主题切换时改的是调色板，样式表本身不重设——重设
    app 级样式表会触发一次全应用 repolish。
    """
    from gui.fluent_theme import TOOLTIP_QSS

    assert "QToolTip" in TOOLTIP_QSS
    assert "palette(tooltipbase)" in TOOLTIP_QSS
    assert "palette(tooltiptext)" in TOOLTIP_QSS
    assert "#" not in TOOLTIP_QSS
    assert "QToolTip" not in LIGHT_QSS
    assert "QToolTip" not in DARK_QSS


@pytest.mark.serial
def test_theme_toggle_swaps_window_qss_and_tooltip_palette(qtbot, isolated_persistent_storage):
    """兜底 QSS 挂窗口不挂 app；tooltip 颜色随主题改调色板。"""
    from PyQt5.QtGui import QPalette
    from PyQt5.QtWidgets import QToolTip

    from gui.fluent_theme import apply_fluent_theme

    app = QApplication.instance()
    previous_theme = qconfig.themeMode.value
    window = None
    try:
        apply_fluent_theme(app, Theme.LIGHT)
        window = MainWindow()
        qtbot.addWidget(window)

        assert window.styleSheet() == LIGHT_QSS
        assert "QDialog" not in app.styleSheet()
        assert QToolTip.palette().color(QPalette.ToolTipBase).name() == "#ffffff"

        window._toggle_theme()

        assert window.styleSheet() == DARK_QSS
        assert QToolTip.palette().color(QPalette.ToolTipBase).name() == "#2b2b2b"
    finally:
        if window is not None:
            window.close()
        apply_fluent_theme(app, previous_theme)


@pytest.mark.serial
def test_light_action_button_colors_survive_lazy_theme_refresh(qtbot):
    """Lazy deep/light changes keep registered button colors after their first paint."""
    from qfluentwidgets import PrimaryPushButton, PushButton

    from gui.design_tokens import get_accent_color, swiss_colors
    from gui.fluent_theme import (
        apply_danger_button_style,
        apply_primary_button_style,
        set_fluent_accent_color,
        set_fluent_theme,
    )
    from subforge_app.accent_colors import DEFAULT_ACCENT_COLOR

    def has_rendered_color(image, expected: str) -> bool:
        return any(
            image.pixelColor(x, y).name() == expected
            for y in range(image.height())
            for x in range(image.width())
        )

    app = QApplication.instance()
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    host = None
    try:
        apply_fluent_theme(app, Theme.LIGHT, accent_color=DEFAULT_ACCENT_COLOR)
        light = swiss_colors(False)
        dark = swiss_colors(True)
        host = QWidget()
        primary = PrimaryPushButton("Primary", host)
        primary.setGeometry(0, 0, 140, 36)
        apply_primary_button_style(primary)
        danger = PushButton("Danger", host)
        danger.setProperty("danger", True)
        danger.setGeometry(0, 44, 140, 36)
        apply_danger_button_style(danger)
        host.resize(300, 88)
        qtbot.addWidget(host)
        host.show()
        QApplication.processEvents()

        primary_image = primary.grab().toImage()
        danger_image = danger.grab().toImage()
        assert primary_image.pixelColor(7, 18).name() == light.accent
        assert has_rendered_color(primary_image, light.on_accent)
        assert danger_image.pixelColor(7, 18).name() == "#f6e8e1"
        assert has_rendered_color(danger_image, "#202323")

        # The widgets are hidden when the lazy update runs, so their custom
        # QSS must be restored by qfluentwidgets' dirty-style watcher on paint.
        host.hide()
        set_fluent_theme(Theme.DARK)
        host.show()
        QApplication.processEvents()

        primary_dark_image = primary.grab().toImage()
        danger_dark_image = danger.grab().toImage()
        assert primary_dark_image.pixelColor(7, 18).name() == dark.accent == light.accent
        assert has_rendered_color(primary_dark_image, dark.on_accent)
        assert danger_dark_image.pixelColor(7, 18).name() == "#392b27"
        assert has_rendered_color(danger_dark_image, "#ecece7")

        host.hide()
        set_fluent_theme(Theme.LIGHT)
        host.show()
        QApplication.processEvents()
        assert primary.grab().toImage().pixelColor(7, 18).name() == light.accent
        assert danger.grab().toImage().pixelColor(7, 18).name() == "#f6e8e1"
    finally:
        if host is not None:
            host.close()
        set_fluent_accent_color(previous_accent)
        apply_fluent_theme(app, previous_theme)


@pytest.mark.serial
def test_color_scheme_follows_app_theme_not_system(qtbot, isolated_persistent_storage):
    """调色板得听应用主题的，不能听系统的。

    Qt 6.5 起按系统「应用模式」发调色板。系统深色 + 应用浅色时 palette(Window)
    仍是近黑，而 Fluent 的 StackedWidget / SettingCard 都是半透明白，叠上去就是
    「浅色控件贴黑底」，完全没有卡片遮挡的地方（比如 SettingCardGroup 的大标题
    那一带）直接就是纯黑；反过来则是一片白。QSS 管不到这层。
    """
    from PyQt5.QtCore import Qt

    app = QApplication.instance()
    hints = app.styleHints()
    if not hasattr(hints, "setColorScheme"):
        pytest.skip("Qt < 6.8 覆盖不了系统色彩方案")

    previous_theme = qconfig.themeMode.value
    try:
        apply_fluent_theme(app, Theme.LIGHT)
        assert hints.colorScheme() == Qt.ColorScheme.Light
        assert app.palette().window().color().lightness() > 200

        apply_fluent_theme(app, Theme.DARK)
        assert hints.colorScheme() == Qt.ColorScheme.Dark
        assert app.palette().window().color().lightness() < 80
    finally:
        apply_fluent_theme(app, previous_theme)


@pytest.mark.serial
def test_theme_switch_defers_preview_recolor(qtbot, isolated_persistent_storage):
    """整表换色不能挤在切换链路里。

    它是链路上唯一跟字幕条数成正比的活儿，几千条要几百毫秒；同步做的话后面的
    背景与 Mica 背板都被顶到它后面，切换看着就是「控件先变、底色后变」。
    """
    app = QApplication.instance()
    previous_theme = qconfig.themeMode.value
    window = None
    try:
        apply_fluent_theme(app, Theme.LIGHT)
        window = MainWindow()
        qtbot.addWidget(window)

        calls = []
        window._recolor_preview_table = lambda: calls.append(1)

        window._on_theme_changed()
        assert calls == []  # 同步阶段不碰表

        qtbot.waitUntil(lambda: calls == [1], timeout=2000)
    finally:
        if window is not None:
            window.close()
        apply_fluent_theme(app, previous_theme)


def test_local_qss_keeps_navigation_pages_transparent():
    nav_selectors = [
        "QWidget#translationWorkspaceInterface",
        "QWidget#batchQueueInterface",
        "QWidget#whisperTranscribeInterface",
        "QWidget#onlineVideoInterface",
        "QWidget#videoSubmissionInterface",
        "QWidget#translationStrategyInterface",
        "QWidget#outputSettingsInterface",
    ]
    for qss in (LIGHT_QSS, DARK_QSS):
        for selector in nav_selectors:
            assert selector in qss
        # 设置页本身不进上面那条页面级规则（它没有自绘背景），但它每个分栏
        # 的 QScrollArea 视口会自绘 palette(Window)，得单独按透明处理。
        assert "QWidget#settingsInterface {" not in qss
        assert (
            "QWidget#settingsInterface QScrollArea > QWidget#qt_scrollarea_viewport"
        ) in qss
        # 术语管理并进设置页后不再是导航页，规则跟着一起撤掉：
        # 留一条永远选不中任何控件的选择器只会让人以为它还在起作用。
        assert "QWidget#termsInterface" not in qss
        assert "QWidget#whisperTranscribeInterface QScrollArea" in qss
        assert "QWidget#whisperTranscribeInterface QScrollArea > QWidget#qt_scrollarea_viewport" in qss
        assert "QWidget#onlineVideoInterface QScrollArea" in qss
        assert "QWidget#videoSubmissionInterface QScrollArea" in qss

        nav_rule = re.search(
            r"QWidget#translationWorkspaceInterface,.*?\{\s*"
            r"background-color:\s*transparent;\s*\}",
            qss,
            re.DOTALL,
        )
        assert nav_rule is not None

        assert (
            "QWidget#translationWorkspaceInterface QScrollArea > "
            "QWidget#qt_scrollarea_viewport > QWidget"
        ) in qss


def _preview_table_with_rows(qtbot, srt_text: str):
    """构造一个已绑定文档的预览表，供代理测试使用。"""
    from core.subtitles import PostProcessSettings, SubtitleDocument

    path = Path(tempfile.mkdtemp()) / "delegate.srt"
    path.write_text(srt_text, encoding="utf-8")

    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    model = SubtitleTableModel(table)
    table.setModel(model)
    model.set_document(SubtitleDocument.load(str(path)), PostProcessSettings())
    return table, model


def test_preview_delegate_uses_foreground_role_color(qtbot):
    """Fluent 代理尊重模型文本色，同时为原文列启用自动换行。"""
    from PyQt5.QtGui import QPalette
    from PyQt5.QtGui import QStandardItemModel

    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    model = QStandardItemModel(1, 4, table)
    table.setModel(model)
    index = model.index(0, COL_SOURCE)
    expected = QColor("#234567")
    model.setData(index, "Plain source text", Qt.DisplayRole)
    model.setData(index, QBrush(expected), Qt.ForegroundRole)

    option = QStyleOptionViewItem()
    option.font = table.font()
    table.subtitle_delegate.initStyleOption(option, index)

    assert option.palette.color(QPalette.Text) == expected
    assert option.features & QStyleOptionViewItem.ViewItemFeature.WrapText


def test_preview_row_height_does_not_depend_on_column_width(qtbot):
    """反馈环的第一环：列宽变化不再改变任何一行的高度。"""
    table, model = _preview_table_with_rows(
        qtbot,
        "1\n00:00:01,000 --> 00:00:02,000\n"
        "一段足够长的字幕文本，窄列宽下必然要换到好几行才放得下。\n\n",
    )
    # 原文列默认 Stretch，setColumnWidth 不生效；改成 Interactive 才能驱动列宽变化
    table.horizontalHeader().setSectionResizeMode(
        COL_SOURCE, QHeaderView.ResizeMode.Interactive
    )
    delegate = table.subtitle_delegate
    option = QStyleOptionViewItem()
    option.font = table.font()

    heights = []
    for width in (150, 300, 600):
        table.setColumnWidth(COL_SOURCE, width)
        heights.append(delegate.sizeHint(option, model.index(0, COL_SOURCE)).height())

    assert heights == [delegate.rowHeight] * 3


def test_preview_delegate_keeps_a_roomy_fixed_row_height(qtbot):
    """四列高度全部等于常量 rowHeight，且仍不低于宽松行高下限。"""
    table, model = _preview_table_with_rows(
        qtbot,
        "1\n00:00:01,000 --> 00:00:02,000\nHi.\n\n",
    )
    delegate = table.subtitle_delegate
    option = QStyleOptionViewItem()
    option.font = table.font()

    for column in range(COLUMN_COUNT):
        hint = delegate.sizeHint(option, model.index(0, column))
        assert hint.height() == delegate.rowHeight

    assert delegate.rowHeight >= delegate.minimumRowHeight
    assert table.verticalHeader().defaultSectionSize() == delegate.rowHeight


def test_preview_visible_lines_drive_the_row_height(qtbot):
    """紧凑档把 rowHeight 与垂直表头的 defaultSectionSize 一起改小。"""
    table, _model = _preview_table_with_rows(
        qtbot,
        "1\n00:00:01,000 --> 00:00:02,000\nHi.\n\n",
    )
    delegate = table.subtitle_delegate
    roomy = delegate.rowHeight

    table.set_visible_lines(2)

    assert delegate.rowHeight < roomy
    assert table.verticalHeader().defaultSectionSize() == delegate.rowHeight

    table.set_visible_lines(5)

    assert delegate.rowHeight > roomy
    assert table.verticalHeader().defaultSectionSize() == delegate.rowHeight


_THREE_LINE_SRT = (
    "1\n00:00:01,000 --> 00:00:02,000\nHello there,\n\n"
    "2\n00:00:02,000 --> 00:00:03,500\nhow are you\n\n"
    "3\n00:00:03,500 --> 00:00:05,000\nI am fine.\n\n"
)


def _loaded_window(window, tmp_path, text: str = _THREE_LINE_SRT):
    path = tmp_path / "edit.srt"
    path.write_text(text, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    window.translation_controller._switch_to_batch_file(str(path))
    return str(path)


def test_preview_model_edit_writes_back_to_document(translation_workspace, tmp_path):
    """译文列改完直接落到 SubtitleDocument，并通知窗口刷新汇总。"""
    window = translation_workspace
    _loaded_window(window, tmp_path)
    model = window.workspace_page.preview_model

    edited = []
    model.translationEdited.connect(edited.append)

    assert model.setData(model.index(1, COL_TRANSLATION), "你好吗", Qt.EditRole)

    assert window.translation_controller._document.translations[2] == "你好吗"
    assert edited == [2]
    assert model.data(model.index(1, COL_TRANSLATION), Qt.DisplayRole) == "你好吗"
    # 清空视为「翻译为空」，与旧表格一致
    assert model.setData(model.index(1, COL_TRANSLATION), "   ", Qt.EditRole)
    assert window.translation_controller._document.translations[2] == EMPTY_PLACEHOLDER


def _subtitle_document(tmp_path, text=_THREE_LINE_SRT):
    from core.subtitles import SubtitleDocument

    path = tmp_path / "edit.srt"
    path.write_text(text, encoding="utf-8")
    return SubtitleDocument.load(str(path))


def _subtitle_post_process_settings():
    from core.subtitles import PostProcessSettings

    defaults = default_ui_settings()
    return PostProcessSettings(
        preserve_model_linebreaks=defaults["preserve_model_linebreaks"],
        target_visual_chars=defaults["target_visual_chars"],
        hard_max_visual_chars=defaults["hard_max_visual_chars"],
    )


def _subtitle_model(tmp_path, text=_THREE_LINE_SRT):
    model = SubtitleTableModel()
    model.set_document(_subtitle_document(tmp_path, text), _subtitle_post_process_settings())
    return model


def test_preview_model_exposes_timestamps_and_editability(qapp, tmp_path):
    model = _subtitle_model(tmp_path)

    assert model.data(model.index(0, COL_START), Qt.DisplayRole) == "00:00:01.000"
    assert model.data(model.index(0, COL_END), Qt.DisplayRole) == "00:00:02.000"
    # 时间列只读，译文列可编辑
    assert not model.flags(model.index(0, COL_START)) & Qt.ItemIsEditable
    assert model.flags(model.index(0, COL_TRANSLATION)) & Qt.ItemIsEditable


def test_preview_model_keeps_full_source_in_cell_and_tooltip(
    qapp, tmp_path
):
    long_source = "This is a deliberately long source line " * 4
    model = _subtitle_model(
        tmp_path,
        f"1\n00:00:01,000 --> 00:00:02,000\n{long_source}\n\n",
    )
    index = model.index(0, COL_SOURCE)

    assert model.data(index, Qt.DisplayRole) == long_source.strip()
    assert model.data(index, Qt.ToolTipRole) == long_source.strip()


def test_merge_rows_joins_text_and_renumbers_ids(tmp_path):
    document = _subtitle_document(tmp_path)
    settings = _subtitle_post_process_settings()
    document.set_translation(1, "你好", settings)
    document.set_translation(2, "你好吗", settings)

    merged_row = document.merge_rows([0, 1], settings)

    assert merged_row == 0
    assert [sub.id for sub in document.subtitles] == [1, 2]
    assert document.subtitles[0].text == "Hello there, how are you"
    assert document.subtitles[0].start == "00:00:01,000"
    assert document.subtitles[0].end == "00:00:03,500"
    # 中文之间不插空格
    assert document.translations[1] == "你好你好吗"
    # 后续行整体前移，译文键跟着重编
    assert document.subtitles[1].text == "I am fine."
    assert 3 not in document.translations
    assert document.structure_edited is True


def test_merge_absorbs_unselected_rows_inside_the_span(tmp_path):
    """跨行选择时中间未选中的行也并入，否则合并后的时间轴会与它重叠。"""
    document = _subtitle_document(tmp_path)

    document.merge_rows([0, 2], _subtitle_post_process_settings())

    assert len(document.subtitles) == 1
    assert document.subtitles[0].text == "Hello there, how are you I am fine."
    assert document.subtitles[0].end == "00:00:05,000"


def test_delete_rows_renumbers_ids_and_remaps_translations(tmp_path):
    document = _subtitle_document(tmp_path)
    settings = _subtitle_post_process_settings()
    document.set_translation(3, "我很好。", settings)

    removed = document.delete_rows([0])

    assert removed == 1
    assert [sub.id for sub in document.subtitles] == [1, 2]
    assert document.subtitles[0].text == "how are you"
    # 原第 3 条的译文跟着它移到 ID 2
    assert document.translations == {2: "我很好。"}
    assert document.structure_edited is True


def test_preview_merge_action_refreshes_the_table(translation_workspace, tmp_path):
    window = translation_workspace
    _loaded_window(window, tmp_path)

    window.workspace_page.preview_table.mergeRequested.emit([0, 1])

    assert window.workspace_page.preview_model.rowCount() == 2
    assert (
        window.workspace_page.preview_model.data(window.workspace_page.preview_model.index(0, COL_SOURCE), Qt.DisplayRole)
        == "Hello there, how are you"
    )
    assert window.workspace_page.preview_model.headerData(1, Qt.Vertical, Qt.DisplayRole) == "2"


def test_preview_has_no_filters_and_keeps_all_rows_visible(translation_workspace, tmp_path):
    window = translation_workspace
    _loaded_window(window, tmp_path)
    settings = window.translation_controller._post_process_settings()
    window.translation_controller._document.set_translation(1, "你好，", settings)
    window.translation_controller._document.fill_missing_as_empty()
    window.translation_controller._populate_preview()
    assert not hasattr(window.workspace_page, "preview_filter_buttons")
    assert window.translation_controller._document.empty_translation_ids == {2, 3}
    assert "空文本/未译 2" in window.workspace_page.preview_count_label.text()
    assert all(
        not window.workspace_page.preview_table.isRowHidden(row)
        for row in range(window.workspace_page.preview_model.rowCount())
    )
    assert window.workspace_page.preview_model.flags(
        window.workspace_page.preview_model.index(1, COL_TRANSLATION)
    ) & Qt.ItemIsEditable

    # 排版设置变化后空译文状态仍从当前文档计算。
    window.target_chars_spin.setValue(window.target_chars_spin.value() + 1)

    assert window.translation_controller._document.empty_translation_ids == {2, 3}
    assert all(
        not window.workspace_page.preview_table.isRowHidden(row)
        for row in range(window.workspace_page.preview_model.rowCount())
    )


def _stub_message_box(monkeypatch, answer: int):
    monkeypatch.setattr("gui.translation_workspace_controller.ask", lambda *a, **k: bool(answer))


def test_preview_delete_action_updates_the_table(translation_workspace, tmp_path, monkeypatch):
    window = translation_workspace
    _loaded_window(window, tmp_path)
    _stub_message_box(monkeypatch, 1)

    window.workspace_page.preview_table.deleteRequested.emit([1])

    assert window.workspace_page.preview_model.rowCount() == 2
    assert [
        window.workspace_page.preview_model.data(window.workspace_page.preview_model.index(row, COL_SOURCE), Qt.DisplayRole)
        for row in range(2)
    ] == ["Hello there,", "I am fine."]


def test_preview_delete_is_cancellable(translation_workspace, tmp_path, monkeypatch):
    window = translation_workspace
    _loaded_window(window, tmp_path)
    _stub_message_box(monkeypatch, 0)

    window.workspace_page.preview_table.deleteRequested.emit([1])

    assert window.workspace_page.preview_model.rowCount() == 3


@pytest.mark.parametrize(
    "key, modifier, signal_name",
    [
        (Qt.Key_M, Qt.ControlModifier, "mergeRequested"),
        (Qt.Key_Delete, Qt.NoModifier, "deleteRequested"),
        (Qt.Key_T, Qt.ControlModifier, "retranslateRequested"),
    ],
)
def test_preview_table_shortcuts_emit_row_requests(
    qtbot, tmp_path, key, modifier, signal_name
):
    """Ctrl+M / Delete / Ctrl+T 与右键菜单走同一条出口。"""
    model = _subtitle_model(tmp_path)
    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    table.setModel(model)
    table.clearSelection()
    table.selectRow(0)
    table.selectionModel().select(
        model.index(1, COL_SOURCE),
        QItemSelectionModel.Select | QItemSelectionModel.Rows,
    )

    received = []
    getattr(table, signal_name).connect(received.append)
    table.keyPressEvent(QKeyEvent(QEvent.KeyPress, key, modifier))

    assert received == [[0, 1]]


def test_preview_table_shortcuts_are_inert_while_translating(qtbot, tmp_path):
    model = _subtitle_model(tmp_path)
    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    table.setModel(model)
    table.selectRow(0)
    table.set_actions_enabled(False)

    received = []
    table.deleteRequested.connect(received.append)
    table.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Delete, Qt.NoModifier))

    assert received == []


def test_structural_edits_are_blocked_while_translating(translation_workspace, tmp_path):
    window = translation_workspace
    _loaded_window(window, tmp_path)

    class _RunningWorker:
        def isRunning(self):
            return True

    window.translation_controller._worker = _RunningWorker()
    try:
        window.workspace_page.preview_table.mergeRequested.emit([0, 1])
        assert window.workspace_page.preview_model.rowCount() == 3
        assert window.translation_controller._document.structure_edited is False
    finally:
        window.translation_controller._worker = None


def test_edited_document_feeds_in_memory_subtitles_to_the_worker(
    translation_workspace, tmp_path
):
    """合并/删除后重新翻译必须用内存字幕，否则 worker 重新解析文件会丢掉编辑。"""
    window = translation_workspace
    path = _loaded_window(window, tmp_path)

    before = window.translation_controller._task_input_for(path)
    assert [sub.text for sub in before.subtitles] == [
        "Hello there,",
        "how are you",
        "I am fine.",
    ]

    window.translation_controller._document.delete_rows([1])

    task_input = window.translation_controller._task_input_for(path)
    assert [sub.text for sub in task_input.subtitles] == [
        "Hello there,",
        "I am fine.",
    ]
    assert list(window.translation_controller._task_inputs_for([path])) == [path]


def test_batch_resume_targets_only_untranslated_subtitles(
    translation_workspace, tmp_path
):
    window = translation_workspace
    path = _loaded_window(window, tmp_path)
    document = window.translation_controller._document_manager.get(path)
    document.set_translation(1, "已有译文", window.translation_controller._post_process_settings())

    task_input = window.translation_controller._task_inputs_for([path])[path]

    assert task_input.selected_ids == (2, 3)
    assert task_input.existing_translations == {1: "已有译文"}
    assert [subtitle.id for subtitle in task_input.subtitles] == [1, 2, 3]


def test_batch_full_retranslate_drops_existing_results(
    translation_workspace, tmp_path
):
    window = translation_workspace
    path = _loaded_window(window, tmp_path)
    document = window.translation_controller._document_manager.get(path)
    for subtitle in document.subtitles:
        document.set_translation(
            subtitle.id, f"已有译文 {subtitle.id}", window.translation_controller._post_process_settings()
        )

    task_input = window.translation_controller._task_inputs_for([path], force_full_retranslate=True)[path]

    assert task_input.selected_ids is None
    assert task_input.existing_translations == {}


def test_batch_full_retranslate_file_done_overwrites_old_results(
    translation_workspace, monkeypatch, tmp_path
):
    window = translation_workspace
    path = _loaded_window(window, tmp_path)
    document = window.translation_controller._document_manager.get(path)
    for subtitle in document.subtitles:
        document.set_translation(
            subtitle.id, f"旧译文 {subtitle.id}", window.translation_controller._post_process_settings()
        )
    exported = []
    monkeypatch.setattr(window.translation_controller, "_submit_auto_export",
        lambda _path, doc: exported.append(dict(doc.raw_translations)),
    )

    replacements = {
        subtitle.id: f"新译文 {subtitle.id}" for subtitle in document.subtitles
    }
    window.translation_controller._on_batch_file_done(
        path,
        replacements,
        result={
            "status": "success",
            "missing_ids": [],
            "replace_existing": True,
        },
    )

    assert document.raw_translations == replacements
    assert exported == [replacements]


def test_interrupted_full_retranslate_retries_without_old_results(
    translation_workspace, tmp_path
):
    window = translation_workspace
    path = _loaded_window(window, tmp_path)
    document = window.translation_controller._document_manager.get(path)
    for subtitle in document.subtitles:
        document.set_translation(
            subtitle.id, f"旧译文 {subtitle.id}", window.translation_controller._post_process_settings()
        )
    window.translation_controller._progress_cache[path] = object()

    task_input = window.translation_controller._task_inputs_for([path])[path]

    assert task_input.selected_ids is None
    assert task_input.existing_translations == {}


def test_batch_results_never_resize_preview_rows(translation_workspace, tmp_path):
    """反馈环的喂料点：写入一批译文只发 dataChanged，不碰行高。"""
    path = tmp_path / "batch.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([str(path)])
    window.translation_controller._switch_to_batch_file(str(path))
    table = window.workspace_page.preview_table
    resize_calls = []
    table.resizeRowToContents = lambda row: resize_calls.append(row)
    table.resizeRowsToContents = lambda: resize_calls.append("all")

    window.translation_controller._on_batch((str(path), {1: "translated text"}))

    assert resize_calls == []
    assert window.translation_controller._document.translations[1] == "translated text"
    assert (
        window.workspace_page.preview_model.data(
            window.workspace_page.preview_model.index(0, COL_TRANSLATION), Qt.DisplayRole
        )
        == "translated text"
    )


def _make_drop_event(mime_data: QMimeData):
    from PyQt5.QtGui import QDropEvent

    return QDropEvent(
        QPointF(0, 0),
        Qt.CopyAction,
        mime_data,
        Qt.LeftButton,
        Qt.NoModifier,
    )


class TimestampRepairTests(unittest.TestCase):
    def test_estimate_uses_min_duration(self) -> None:
        self.assertEqual(estimate_text_duration_ms("OK"), 800)

    def test_estimate_matches_ellipsis_before_single_periods(self) -> None:
        self.assertEqual(estimate_text_duration_ms("Wait..."), 1160)
        self.assertEqual(estimate_text_duration_ms("Wait…"), 1160)
        self.assertEqual(estimate_text_duration_ms("Wait……"), 1160)

    def test_repairs_only_entries_over_ratio(self) -> None:
        content = (
            "1\n"
            "00:00:00,000 --> 00:00:01,000\n"
            "Hello.\n\n"
            "2\n"
            "00:00:01,500 --> 00:01:01,500\n"
            "OK\n\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.srt"
            path.write_text(content, encoding="utf-8")

            result = repair_srt_timestamps(path, TimestampRepairSettings())

            self.assertEqual(result.total_entries, 2)
            self.assertEqual(result.repaired_entries, 1)
            output = path.read_text(encoding="utf-8")
            self.assertIn("00:00:00,000 --> 00:00:01,000", output)
            self.assertIn("00:01:00,700 --> 00:01:01,500", output)

    def test_repaired_start_avoids_previous_entry_overlap(self) -> None:
        content = (
            "1\n"
            "00:00:00,000 --> 00:00:10,000\n"
            "Hello.\n\n"
            "2\n"
            "00:00:00,000 --> 00:00:10,500\n"
            "OK\n\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.srt"
            path.write_text(content, encoding="utf-8")

            repair_srt_timestamps(path, TimestampRepairSettings())

            output = path.read_text(encoding="utf-8")
            self.assertIn("00:00:10,001 --> 00:00:10,500", output)

    def test_preserves_utf8_bom_when_repairing(self) -> None:
        content = (
            "1\r\n"
            "00:00:00,000 --> 00:00:30,000\r\n"
            "OK\r\n\r\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.srt"
            path.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))

            repair_srt_timestamps(path, TimestampRepairSettings())

            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
            self.assertIn(
                "00:00:29,200 --> 00:00:30,000".encode("utf-8"),
                data,
            )


def _progress_event(path: str, sequence: int, **overrides) -> TranslationProgress:
    fields = {
        "run_id": "run-a",
        "path": path,
        "sequence": sequence,
        "batch_index": 1,
        "total_batches": 10,
        "target_count": 100,
        "phase": PHASE_RUNNING,
    }
    fields.update(overrides)
    return TranslationProgress(**fields)


def test_progress_reducer_overall_is_monotonic_and_selection_independent():
    """固定分母下总体值随已落定条数增加，且与选中哪个文件无关。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"A.srt": 100, "B.srt": 100})

    seen = []
    for step in range(1, 51):
        for path in ("A.srt", "B.srt"):
            reducer.apply(
                _progress_event(
                    path,
                    step,
                    batch_index=min(10, step // 5 + 1),
                    settled_count=step * 2,
                    succeeded_count=step * 2,
                )
            )
            seen.append(reducer.view().percent)

    assert seen == sorted(seen), "总体进度出现了回退"
    assert seen[-1] == 100
    assert reducer.view("A.srt").percent == reducer.view("B.srt").percent
    assert "总体 200/200 条" in reducer.view().label
    # 标签会跟着当前选中文件走，但分母不变。
    assert "A.srt" in reducer.view("A.srt").label
    assert "B.srt" in reducer.view("B.srt").label


def test_progress_reducer_recalculates_percentage_when_live_tasks_are_added():
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"existing.srt": 880})
    reducer.apply(
        _progress_event(
            "existing.srt",
            1,
            target_count=880,
            settled_count=880,
            succeeded_count=880,
        )
    )
    assert reducer.view().percent == 100

    reducer.register_task("added.srt", 395)

    view = reducer.view()
    assert view.settled_count == 880
    assert view.target_count == 1275
    assert view.percent == 69
    assert "总体 880/1275 条 (69%)" in view.label


def test_progress_reducer_adds_current_run_progress_to_existing_baselines():
    reducer = ProgressReducer()
    reducer.begin_run(
        "run-a",
        {"continued.srt": 2140, "new.srt": 144},
        succeeded_baselines={"continued.srt": 1367, "new.srt": 0},
    )

    initial = reducer.view()
    assert initial.settled_count == 1367
    assert initial.target_count == 2284
    assert initial.percent == 59

    reducer.apply(
        _progress_event(
            "continued.srt",
            1,
            target_count=773,
            settled_count=26,
            succeeded_count=26,
        )
    )
    reducer.apply(
        _progress_event(
            "new.srt",
            1,
            target_count=144,
            settled_count=64,
            succeeded_count=64,
        )
    )

    view = reducer.view()
    assert view.settled_count == 1457
    assert view.succeeded_count == 1457
    assert view.target_count == 2284
    assert view.percent == 63

    reducer.settle(
        "continued.srt",
        target_count=2140,
        succeeded_count=1400,
        failed_count=0,
    )
    assert reducer.task("continued.srt").succeeded_count == 1400


def test_batch_current_item_shows_overall_progress_and_selected_file_detail(
    translation_workspace, tmp_path
):
    completed_file = tmp_path / "completed.srt"
    translating_file = tmp_path / "translating.srt"
    completed_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    translating_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    completed_path = str(completed_file.resolve())
    translating_path = str(translating_file.resolve())
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([completed_path, translating_path])
    window.translation_controller._on_batch((completed_path, {1: "完成一", 2: "完成二"}))
    window.translation_controller._on_batch((translating_path, {1: "进行中"}))

    window.translation_controller._progress.begin_run(
        "run-a", {completed_path: 2, translating_path: 2}
    )
    window.translation_controller._progress.apply(
        _progress_event(
            completed_path,
            1,
            target_count=2,
            settled_count=2,
            succeeded_count=2,
            batch_index=1,
            total_batches=1,
        )
    )
    window.translation_controller._progress.settle(
        completed_path, target_count=2, succeeded_count=2, failed_count=0
    )
    window.translation_controller._progress.apply(
        _progress_event(
            translating_path,
            1,
            target_count=2,
            settled_count=1,
            succeeded_count=1,
            batch_index=1,
            total_batches=2,
        )
    )
    window.translation_controller._batch_completed_paths.add(completed_path)
    window.translation_controller._batch_active_paths.add(translating_path)
    window.translation_controller._switch_to_batch_file(translating_path)
    window.translation_controller._update_batch_list()

    selector = window.workspace_page.translation_document_list
    completed_id = window.translation_controller._translation_session_manager.document_id_for_path(completed_path)
    translating_id = window.translation_controller._translation_session_manager.document_id_for_path(translating_path)
    selector.setCurrentIndex(selector.findData(completed_id))

    assert window.translation_controller._document_manager.active_path == completed_path
    assert window.workspace_page.progress_bar.value() == 75
    assert "总体 3/4 条 (75%)" in window.workspace_page.progress_label.text()
    assert "已完成" in window.workspace_page.progress_label.text()
    assert completed_file.name in window.workspace_page.progress_label.text()

    selector.setCurrentIndex(selector.findData(translating_id))

    assert window.translation_controller._document_manager.active_path == translating_path
    assert window.workspace_page.progress_bar.value() == 75
    assert "总体 3/4 条 (75%)" in window.workspace_page.progress_label.text()
    assert "翻译中" in window.workspace_page.progress_label.text()
    assert "1/2 条" in window.workspace_page.progress_label.text()
    assert completed_file.name not in window.workspace_page.progress_label.text()


def test_single_start_in_batch_list_shows_live_progress(
    translation_workspace, monkeypatch, tmp_path, qtbot
):
    selected_file = tmp_path / "selected-single.srt"
    other_file = tmp_path / "other.srt"
    selected_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    other_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    selected_path = str(selected_file.resolve())
    other_path = str(other_file.resolve())
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([selected_path, other_path])
    window.translation_controller._switch_to_batch_file(selected_path)
    window.api_config.base_url = "http://localhost/v1"
    window.api_config.model = "test"
    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", lambda self: None)

    window.translation_controller._on_start()
    worker = window.translation_controller._batch_worker
    task = window.translation_controller._translation_tasks.active_task()
    assert worker is not None
    assert task is not None

    try:
        # 当前范围同样使用批次工作线程，行内结果只更新对应文档。
        worker.file_start_signal.emit(selected_path)
        worker.batch_signal.emit((selected_path, {1: "本轮译文"}))
        worker.progress_signal.emit(
            _progress_event(
                selected_path,
                1,
                run_id=task.run_id,
                target_count=2,
                settled_count=1,
                succeeded_count=1,
                batch_index=1,
                total_batches=2,
            )
        )

        document_id = window.translation_controller._translation_session_manager.document_id_for_path(selected_path)
        selector = window.workspace_page.translation_document_list
        item_index = selector.findData(document_id)
        assert window.workspace_page.progress_bar.value() == 50
        assert "翻译中" in window.workspace_page.progress_label.text()
        assert "1/2 条" in window.workspace_page.progress_label.text()
        assert "未完成" not in window.workspace_page.progress_label.text()
        assert "翻译中" in selector.itemText(item_index)
        assert window.workspace_page.current_document_progress_label.text().startswith("当前：1/2 · 已保存")
    finally:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._on_batch_worker_finished(worker)


def test_explicit_full_retranslation_clears_previous_translations_and_repaints(
    translation_workspace, monkeypatch, tmp_path, qtbot
):
    """明确的「重新翻译当前整篇」发的是整篇，开工时就要把旧译文清空并重绘。

    过去它只是不带 existing 地重译整篇，却不动文档：旧译文一直留在表格里被
    逐批覆盖，用户完全看不出它和「继续翻译」的区别。
    """
    srt_file = tmp_path / "partly-translated.srt"
    srt_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    path = str(srt_file.resolve())
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([path])
    window.translation_controller._switch_to_batch_file(path)
    window.translation_controller._on_batch((path, {1: "上一轮的译文"}))
    assert window.translation_controller._document.translated_count() == 1

    window.api_config.base_url = "http://localhost/v1"
    window.api_config.model = "test"
    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", lambda self: None)
    repainted = []
    window.workspace_page.preview_model.dataChanged.connect(
        lambda top_left, bottom_right, roles=None: repainted.append(
            (top_left.row(), bottom_right.row())
        )
    )

    monkeypatch.setattr(controller_module, "ask", lambda *args, **kwargs: True)
    window.translation_controller._on_retranslate_current_full()
    worker = window.translation_controller._batch_worker
    task = window.translation_controller._translation_tasks.active_task()
    assert worker is not None and task is not None

    try:
        worker.file_start_signal.emit(path)
        assert window.translation_controller._document.translated_count() == 0
        assert window.translation_controller._document.untranslated_ids() == [1, 2]
        # 清空要落到管理器里，否则切走再切回来旧译文又回来了。
        assert window.translation_controller._document_manager.get(path).translated_count() == 0
        assert worker.task_inputs[path].existing_translations == {}
        assert worker.task_inputs[path].selected_ids is None
        # 整表重绘且不藏表：用户当场就看到译文列空了。
        assert (0, len(window.translation_controller._document.subtitles) - 1) in repainted
        assert not window.workspace_page.preview_group.isHidden()
        assert window.translation_controller._batch_item_text(path).startswith("翻译中")
    finally:
        window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
        window.translation_controller._on_batch_worker_finished(worker)


def test_background_progress_keeps_selected_batch_file_detail(
    translation_workspace, tmp_path
):
    first_file = tmp_path / "first.srt"
    selected_file = tmp_path / "selected.srt"
    first_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    selected_file.write_text(_MINIMAL_SRT, encoding="utf-8")
    first_path = str(first_file.resolve())
    selected_path = str(selected_file.resolve())
    window = translation_workspace
    window.translation_controller._add_batch_file_paths([first_path, selected_path])
    window.translation_controller._batch_active_paths.update({first_path, selected_path})
    window.translation_controller._progress.begin_run("run-a", {first_path: 2, selected_path: 2})
    window.translation_controller._progress.apply(
        _progress_event(
            selected_path, 1, target_count=2, settled_count=1, succeeded_count=1
        )
    )
    window.translation_controller._switch_to_batch_file(selected_path)

    window.translation_controller._on_translation_progress(
        _progress_event(
            first_path, 1, target_count=2, settled_count=1, succeeded_count=1
        )
    )

    assert window.workspace_page.progress_bar.value() == 50
    assert "总体 2/4 条 (50%)" in window.workspace_page.progress_label.text()
    assert selected_file.name in window.workspace_page.progress_label.text()
    assert first_file.name not in window.workspace_page.progress_label.text()


def test_progress_reducer_rejects_progress_that_arrives_after_a_task_settled():
    """progress -> file_done -> 迟到 progress：终态不许回滚。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"A.srt": 100})
    reducer.apply(_progress_event("A.srt", 1, settled_count=60, succeeded_count=60))
    assert reducer.view().percent == 60

    reducer.settle("A.srt", target_count=100, succeeded_count=100, failed_count=0)
    assert reducer.view().percent == 100

    accepted = reducer.apply(
        _progress_event("A.srt", 99, settled_count=61, succeeded_count=61)
    )

    assert accepted is False
    assert reducer.view().percent == 100


def test_progress_reducer_rejects_events_from_a_previous_run():
    """run A 结束后 run B 翻译同一路径，A 的迟到事件必须被拒绝。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"A.srt": 100})
    reducer.apply(_progress_event("A.srt", 5, settled_count=100, succeeded_count=100))

    reducer.begin_run("run-b", {"A.srt": 100})
    assert reducer.view().percent == 0

    stale = reducer.apply(
        _progress_event("A.srt", 6, settled_count=100, succeeded_count=100)
    )
    fresh = reducer.apply(
        _progress_event(
            "A.srt", 1, run_id="run-b", settled_count=10, succeeded_count=10
        )
    )

    assert stale is False
    assert fresh is True
    assert reducer.view().percent == 10


def test_progress_reducer_ignores_degenerate_events():
    """total=0、越界计数和重复事件都不该污染 UI。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"A.srt": 10})

    assert reducer.apply(None) is False
    assert reducer.apply(_progress_event("", 1)) is False
    # 分母为 0：不崩，也不会算出 100%。
    assert reducer.apply(
        _progress_event("A.srt", 1, total_batches=0, batch_index=0, target_count=0)
    ) is True
    assert reducer.view().percent == 0

    # 越界：落定数被夹到目标条数以内。
    reducer.apply(
        _progress_event(
            "A.srt", 2, target_count=10, settled_count=999, succeeded_count=999
        )
    )
    assert reducer.view().percent == 100
    assert reducer.task("A.srt").settled_count == 10

    # 重复序号：直接丢弃。
    assert reducer.apply(
        _progress_event("A.srt", 2, target_count=10, settled_count=1)
    ) is False


def test_cancelled_single_translation_keeps_the_ratio_it_stopped_at(
    translation_workspace, tmp_path
):
    """40% 时取消保持 40%，不跳到 100%。"""
    window = translation_workspace
    srt_path = tmp_path / "cancel.srt"
    srt_path.write_text(
        "".join(
            f"{index}\n"
            f"00:00:{index:02d},000 --> 00:00:{index + 1:02d},000\n"
            f"line {index}\n\n"
            for index in range(1, 11)
        ),
        encoding="utf-8",
    )
    path = str(srt_path.resolve())
    window.translation_controller._add_batch_file_paths([path])
    window.translation_controller._switch_to_batch_file(path)

    window.translation_controller._single_run_path = path
    window.translation_controller._single_run_target = 10
    window.translation_controller._progress.begin_run("run-a", {path: 10})
    window.translation_controller._on_translation_progress(
        _progress_event(
            path, 1, target_count=10, settled_count=4, succeeded_count=4,
            batch_index=2, total_batches=5,
        )
    )
    assert window.workspace_page.progress_bar.value() == 40

    window.translation_controller._on_finished({index: f"译文 {index}" for index in range(1, 5)}, True)

    assert window.workspace_page.progress_bar.value() == 40
    assert "已停止" in window.workspace_page.progress_label.text()


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# LLMClient 生命周期与重试预算（批次 8a：S1 P3）
# ---------------------------------------------------------------------------
def test_a_cancelled_client_can_be_resumed():
    """``cancel()`` 是粘性的，但必须存在解除入口，否则实例只能丢弃重建。"""
    response = _FakeResponse(
        {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    )
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client.cancel()

    client._session = _FakeSession([response])
    with pytest.raises(TranslationStoppedError):
        client.chat("system", "user", RequestOptions(max_retries=1, force_json=False))

    client.resume()
    assert client.chat(
        "system", "user", RequestOptions(max_retries=1, force_json=False)
    ) == "ok"


def test_cancel_still_blocks_requests_until_resume_is_called():
    """正向对照：``resume()`` 之前取消仍然生效，不是把标志改成永远为假。"""
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = _FakeSession(
        [_FakeResponse({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})]
    )
    client.cancel()

    with pytest.raises(TranslationStoppedError):
        client.chat("system", "user", RequestOptions(max_retries=1, force_json=False))


def test_zero_max_retries_still_sends_exactly_one_request():
    """``max_retries<=0`` 原本一次请求都不发，直接抛无 kind 的「未知错误」。"""
    session = _FakeSession(
        [_FakeResponse({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})]
    )
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = session

    result = client.chat("system", "user", RequestOptions(max_retries=0, force_json=False))

    assert result == "ok"
    assert len(session.payloads) == 1


def test_a_positive_retry_budget_is_unchanged():
    """正向对照：正常预算的尝试次数不受钳制影响。"""
    session = _FakeSession(
        [
            _FakeResponse({}, 500),
            _FakeResponse({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}),
        ]
    )
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = session

    import core.llm.client as _client_module

    original = _client_module._wait_interruptible
    try:
        _client_module._wait_interruptible = lambda *args, **kwargs: None
        result = client.chat(
            "system", "user", RequestOptions(max_retries=2, force_json=False)
        )
    finally:
        _client_module._wait_interruptible = original

    assert result == "ok"
    assert len(session.payloads) == 2


def test_empty_content_retry_backs_off_like_every_other_retry_branch():
    """空内容重试必须退避：裸 continue 会连续打三枪，也压缩用户按停止的窗口。"""
    import core.llm.client as _client_module

    waits = []
    session = _FakeSession(
        [
            _FakeResponse({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}),
            _FakeResponse({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}),
        ]
    )
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = session

    original = _client_module._wait_interruptible
    try:
        _client_module._wait_interruptible = lambda wait, checker: waits.append(wait)
        result = client.chat(
            "system", "user", RequestOptions(max_retries=2, force_json=False)
        )
    finally:
        _client_module._wait_interruptible = original

    assert result == "ok"
    assert len(session.payloads) == 2
    assert waits and all(wait > 0 for wait in waits)


def test_a_successful_first_attempt_never_waits():
    """正向对照：没有重试就不该有任何等待。"""
    import core.llm.client as _client_module

    waits = []
    client = LLMClient(APIConfig(base_url="https://example.test/v1", model="test-model"))
    client._session = _FakeSession(
        [_FakeResponse({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})]
    )

    original = _client_module._wait_interruptible
    try:
        _client_module._wait_interruptible = lambda wait, checker: waits.append(wait)
        client.chat("system", "user", RequestOptions(max_retries=3, force_json=False))
    finally:
        _client_module._wait_interruptible = original

    assert waits == []


# --- 批次 8c：S5 whisper P3 ---------------------------------------------------


@pytest.mark.parametrize(
    "dir_name",
    ["2024.10.05", "字幕.输出", "My.Movie"],
)
def test_a_dotted_output_directory_that_does_not_exist_yet_is_still_a_directory(
    tmp_path, dir_name
):
    """S5-9：含点号且尚未创建的输出目录不得被当成输出文件。"""
    input_path = tmp_path / "audio.wav"
    input_path.write_bytes(b"RIFF")
    out_dir = tmp_path / dir_name

    output_path, fmt, stem, lock_path = _resolve_output(
        argparse.Namespace(input=str(input_path), output=str(out_dir), format="srt"),
        "srt",
    )
    try:
        assert fmt == "srt"
        assert Path(output_path) == out_dir / "audio.srt"
    finally:
        if lock_path:
            Path(lock_path).unlink(missing_ok=True)


def test_an_explicit_output_file_with_a_known_extension_is_still_a_file(tmp_path):
    """正向对照：带受支持扩展名的 --output 仍按输出文件解释。"""
    input_path = tmp_path / "audio.wav"
    input_path.write_bytes(b"RIFF")
    target = tmp_path / "out.vtt"

    output_path, fmt, stem, lock_path = _resolve_output(
        argparse.Namespace(input=str(input_path), output=str(target), format="vtt"),
        "srt",
    )
    assert lock_path is None
    assert fmt == "vtt"
    assert Path(output_path) == target


def _partial_output_popen(exit_code, attempted):
    """whisper-cli 替身：先写一份半截输出，再以 ``exit_code`` 退出。"""

    class FakePopen:
        def __init__(self, command, **kwargs):
            attempted.append(command[0])
            self.command = command
            self.stdout = StringIO("")
            self.stderr = StringIO("error: crashed halfway\n")
            self.returncode = exit_code
            stem = Path(command[command.index("-of") + 1])
            stem.with_suffix(".srt").write_text("1\n00:00:0", encoding="utf-8")

        def wait(self, timeout=None):
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            pass

    return FakePopen


def test_a_crashed_run_does_not_leave_its_half_written_output_behind(
    monkeypatch, tmp_path
):
    """S5-13：本次运行新建的半截输出必须在抛错前删掉。"""
    from whisper_transcribe.transcriber import _run_one

    exe = tmp_path / "whisper-cli.exe"
    audio = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    for path in (exe, audio, model):
        path.write_bytes(b"x")
    stem = tmp_path / "out"
    output_path = stem.with_suffix(".srt")
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _partial_output_popen(3, []),
    )

    with pytest.raises(errors.TranscribeFailed):
        _run_one(
            str(exe),
            _whisper_backend_args(tmp_path, audio, model),
            str(model), "-osrt", [], [], {},
            str(audio), str(stem), str(output_path),
        )

    assert not output_path.exists()


def test_a_crashed_run_never_deletes_an_output_file_that_already_existed(
    monkeypatch, tmp_path
):
    """正向对照：进入本次运行时就存在的输出文件是用户数据，绝不能被删。"""
    from whisper_transcribe.transcriber import _run_one

    exe = tmp_path / "whisper-cli.exe"
    audio = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    for path in (exe, audio, model):
        path.write_bytes(b"x")
    stem = tmp_path / "out"
    output_path = stem.with_suffix(".srt")
    output_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _partial_output_popen(3, []),
    )

    with pytest.raises(errors.TranscribeFailed):
        _run_one(
            str(exe),
            _whisper_backend_args(tmp_path, audio, model),
            str(model), "-osrt", [], [], {},
            str(audio), str(stem), str(output_path),
        )

    assert output_path.exists()


def test_path_typed_advanced_arguments_are_absolutized(monkeypatch, tmp_path):
    """S5-14：whisper-cli 以 cwd=dirname(exe) 启动，路径型进阶参数必须先绝对化。"""
    from whisper_transcribe.transcriber import _build_advanced_args

    monkeypatch.chdir(tmp_path)
    args = _build_advanced_args(
        {"font_path": "fonts/courier.ttf", "grammar": "rules/g.gbnf"}
    )

    assert args[args.index("-fp") + 1] == str(tmp_path / "fonts" / "courier.ttf")
    assert args[args.index("--grammar") + 1] == str(tmp_path / "rules" / "g.gbnf")


def test_the_dtw_model_name_is_not_treated_as_a_path(monkeypatch, tmp_path):
    """正向对照：``-dtw`` 的取值是模型名（如 base.en），绝对化会把它变成废值。"""
    from whisper_transcribe.transcriber import _build_advanced_args

    monkeypatch.chdir(tmp_path)
    args = _build_advanced_args({"dtw": "base.en", "prompt": "keep me"})

    assert args[args.index("-dtw") + 1] == "base.en"
    assert args[args.index("--prompt") + 1] == "keep me"


def test_the_timeout_help_text_states_that_it_covers_the_whole_pipeline():
    """S5-12：``--timeout`` 是 ffmpeg + whisper-cli 的整体预算，帮助文案必须这么写。"""
    parser = build_parser()
    help_text = next(
        action.help for action in parser._actions if "--timeout" in action.option_strings
    )

    assert "ffmpeg" in help_text
    assert "whisper-cli" in help_text


def test_the_pipeline_deadline_is_set_once_and_shared_by_both_stages():
    """正向对照（口径锁定）：第二次 set_timeout 是空操作，两阶段共用同一条截止线。"""
    from whisper_transcribe.transcriber import TranscribeRunContext

    context = TranscribeRunContext()
    context.set_timeout(600)
    first_deadline = context.deadline
    context.set_timeout(5)

    assert context.deadline == first_deadline


def test_stale_output_residue_is_reclaimed_but_fresh_residue_is_left_alone(tmp_path):
    """S5-10：输出目录里过期的 .tmp_repair / .tmp_postprocess 必须被回收。"""
    from whisper_transcribe.temp_cleanup import (
        OUTPUT_RESIDUE_MAX_AGE_SECONDS,
        sweep_output_residue,
    )

    stale_repair = tmp_path / "video.srt.tmp_repair"
    stale_post = tmp_path / "video.srt.tmp_postprocess"
    fresh = tmp_path / "other.srt.tmp_repair"
    keeper = tmp_path / "video.srt"
    for path in (stale_repair, stale_post, fresh, keeper):
        path.write_text("x", encoding="utf-8")
    old = time.time() - OUTPUT_RESIDUE_MAX_AGE_SECONDS - 60
    for path in (stale_repair, stale_post):
        os.utime(path, (old, old))

    result = sweep_output_residue(tmp_path)

    assert result.removed_files == 2
    assert not stale_repair.exists() and not stale_post.exists()
    assert fresh.exists() and keeper.exists()


def test_a_transcription_run_reclaims_stale_residue_in_its_output_directory(
    monkeypatch, tmp_path
):
    """S5-10 端到端：一次成功的转录会顺手收掉输出目录里上一次崩溃的残留。"""
    from whisper_transcribe.temp_cleanup import OUTPUT_RESIDUE_MAX_AGE_SECONDS

    input_path, model, vad, gpu, cpu = _whisper_backend_fixture(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    residue = out_dir / "previous.srt.tmp_postprocess"
    residue.write_text("half", encoding="utf-8")
    old = time.time() - OUTPUT_RESIDUE_MAX_AGE_SECONDS - 60
    os.utime(residue, (old, old))

    monkeypatch.setattr(
        "whisper_transcribe.transcriber.paths.resolve_executables",
        lambda *_args, **_kwargs: [str(cpu)],
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        _fake_whisper_popen({str(cpu): (0, "", True)}, []),
    )

    result = transcribe(
        _whisper_backend_args(tmp_path, input_path, model),
        overrides={"vad": {"model": str(vad)}},
    )

    assert Path(result).is_file()
    assert not residue.exists()


def test_stale_stop_flags_next_to_the_media_are_reclaimed_at_launch(qtbot, tmp_path):
    """S5-11：无主的 `.whisper_stop` 残留必须在下一次启动同一媒体时被收掉。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "movie.mp4"
    media.write_bytes(b"x")
    from whisper_transcribe.config import stop_flag_path

    orphan = Path(stop_flag_path(str(media), uuid.uuid4().hex))
    orphan.write_text("", encoding="utf-8")
    unrelated = tmp_path / "other.mp4.deadbeef.whisper_stop"
    unrelated.write_text("", encoding="utf-8")
    not_ours = tmp_path / "movie.mp4.notatoken.whisper_stop"
    not_ours.write_text("", encoding="utf-8")

    page._reclaim_stale_stop_flags(str(media))

    assert not orphan.exists()
    assert unrelated.exists()
    assert not_ours.exists()


def test_a_running_jobs_stop_flag_is_never_reclaimed(qtbot, tmp_path):
    """正向对照：仍在跑的任务的停止标志绝不能被当成残留删掉。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "movie.mp4"
    media.write_bytes(b"x")
    from whisper_transcribe.config import stop_flag_path

    live_token = uuid.uuid4().hex
    live_flag = Path(stop_flag_path(str(media), live_token))
    live_flag.write_text("", encoding="utf-8")
    page._jobs[object()] = {"input": str(media), "job_token": live_token}

    page._reclaim_stale_stop_flags(str(media))

    assert live_flag.exists()


# --- 批次 8c：S6 翻译主链路 GUI P3 -------------------------------------------


def test_a_late_settle_can_neither_uncancel_a_task_nor_push_it_to_100():
    """S6-7：settle 过去无视终态，迟到的非取消 settle 能抹掉取消并补成 100%。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"A.srt": 10})
    reducer.apply(_progress_event("A.srt", 1, target_count=10, succeeded_count=4,
                                  settled_count=4))
    reducer.settle("A.srt", target_count=10, succeeded_count=4, failed_count=0,
                   cancelled=True)
    cancelled_view = reducer.view()

    accepted = reducer.settle("A.srt", target_count=10, failed_count=6)

    assert accepted is False
    assert reducer.task("A.srt").cancelled is True
    assert reducer.view().percent == cancelled_view.percent
    assert reducer.view().percent != 100


def test_a_first_settle_and_a_monotonic_follow_up_are_still_accepted():
    """正向对照：非取消终态的后续 settle 仍可单调抬升计数，闸门只挡取消方向。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"A.srt": 10})

    assert reducer.settle("A.srt", target_count=10, succeeded_count=6,
                          failed_count=0) is True
    assert reducer.settle("A.srt", target_count=10, succeeded_count=10,
                          failed_count=0) is True
    assert reducer.view().percent == 100


def test_settling_an_empty_path_never_creates_a_ghost_task():
    """S6-8：空 path 会新建一条幽灵任务并稀释总体分母。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"a.srt": 10})
    reducer.apply(_progress_event("a.srt", 1, target_count=10, succeeded_count=10,
                                  settled_count=10))

    accepted = reducer.settle("", target_count=10, succeeded_count=0, failed_count=10)

    assert accepted is False
    assert [task.path for task in reducer.tasks()] == ["a.srt"]
    assert reducer.view().task_count == 1
    assert reducer.view().target_count == 10


def test_settling_a_real_path_still_registers_the_task():
    """正向对照：非空 path 照常落地，闸门只挡空串。"""
    reducer = ProgressReducer()
    reducer.begin_run("run-a", {"a.srt": 10})

    assert reducer.settle("b.srt", target_count=10, succeeded_count=10,
                          failed_count=0) is True
    assert "b.srt" in [task.path for task in reducer.tasks()]


def _document_manager_with_one_file(tmp_path):
    from gui.document_manager import DocumentManager

    srt = tmp_path / "Movie.srt"
    srt.write_text(_MINIMAL_SRT, encoding="utf-8")
    manager = DocumentManager()
    added = manager.import_paths([str(srt)])
    assert added
    return manager, added[0]


def test_document_manager_write_side_normalizes_paths_like_the_read_side(tmp_path):
    """S6-11：写侧过去是纯字典操作，非规范写法在读侧命中、写侧静默 no-op。"""
    from core.subtitles.model import SubtitleDocument

    manager, key = _document_manager_with_one_file(tmp_path)
    # QFileDialog 在 Windows 上返回正斜杠；读侧 get() 已经能命中这种写法。
    unnormalized = key.replace("\\", "/")
    assert manager.get(unnormalized) is not None

    replacement = SubtitleDocument.load(key)
    manager.replace(unnormalized, replacement)
    manager.set_error(unnormalized, "boom")

    assert manager.get(key) is replacement
    assert manager.get_error(key) == "boom"

    manager.clear_error(unnormalized)
    assert manager.get_error(key) == ""

    manager.remove_paths({unnormalized})
    assert manager.get(key) is None
    assert len(manager) == 0


def test_document_manager_still_ignores_paths_it_never_imported(tmp_path):
    """正向对照：归一化不得把「没导入过的路径」变成能写进去的 key。"""
    from core.subtitles.model import SubtitleDocument

    manager, key = _document_manager_with_one_file(tmp_path)
    stranger = str(tmp_path / "Other.srt")

    manager.replace(stranger, SubtitleDocument.load(key))
    manager.remove_paths({stranger})

    assert len(manager) == 1
    assert manager.get(key) is not None


def test_a_failed_worker_attach_is_reported_instead_of_silently_ignored(
    translation_workspace, caplog
):
    """S6-6：附着失败过去在全部调用点被忽略，失败点不留任何日志。"""
    window = translation_workspace
    task = window.translation_controller._translation_tasks.try_start("single", ["a.srt"], {"a.srt": 1})
    assert task is not None
    first = object()
    assert window.translation_controller._translation_tasks.attach_worker(task, first) is True

    with caplog.at_level(logging.ERROR, logger="gui.main_window"):
        attached = window.translation_controller._attach_worker_or_report(task, object(), site="probe")

    assert attached is False
    assert any("worker 附着失败" in record.getMessage() for record in caplog.records)
    # 已有的归属不得被抢走。
    assert task.worker is first


def test_a_successful_worker_attach_stays_silent(translation_workspace, caplog):
    """正向对照：正常附着返回 True，且不写 error 日志。"""
    window = translation_workspace
    task = window.translation_controller._translation_tasks.try_start("single", ["a.srt"], {"a.srt": 1})
    assert task is not None
    worker = object()

    with caplog.at_level(logging.ERROR, logger="gui.main_window"):
        attached = window.translation_controller._attach_worker_or_report(task, worker, site="probe")

    assert attached is True
    assert task.worker is worker
    assert not [r for r in caplog.records if r.name == "gui.main_window"]


def test_a_none_task_never_reaches_attach_worker(translation_workspace):
    """正向对照：task 为 None 时也走同一条报告路径，不抛 AttributeError。"""
    window = translation_workspace

    assert window.translation_controller._attach_worker_or_report(None, object(), site="probe") is False


def test_the_retranslate_finish_handler_renders_the_capability_table_once(monkeypatch):
    """S6-10：4785/4786 两行完全相同，重译结束会白白多重绘一次全表。"""
    source = inspect.getsource(
        TranslationWorkspaceController._on_retranslate_worker_finished
    )
    renders = source.count("self._render_translation_capabilities()")

    assert renders == 1


def test_closing_while_a_video_title_is_translating_asks_the_worker_to_stop(
    isolated_main_window,
):
    """S6-12：只提示不请求停止会让用户干等一次完整的 LLM 往返。"""
    window = isolated_main_window

    class _FakeTitleWorker:
        def __init__(self):
            self.stop_requested = False

        def isRunning(self):
            return True

        def request_stop(self):
            self.stop_requested = True

    workers = [_FakeTitleWorker(), _FakeTitleWorker()]
    window._video_title_workers.update(workers)
    event = QCloseEvent()

    window.closeEvent(event)

    # 并发跑几条就得全部请求停止，漏掉任何一条都会让关闭再次干等一次 LLM 往返。
    assert [worker.stop_requested for worker in workers] == [True, True]
    assert not event.isAccepted()
    window._video_title_workers.clear()


def test_a_failed_snapshot_capture_still_replays_the_deferred_reformat(
    translation_workspace, monkeypatch
):
    """S6-9：裸赋值 `_run_snapshot = None` 会跳过运行期被推迟的排版重排。"""
    window = translation_workspace
    monkeypatch.setattr(window.translation_controller, "_capture_translation_snapshot",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    replayed = []
    monkeypatch.setattr(window.translation_controller, "_reformat_documents_for_post_process",
        lambda: replayed.append(True),
    )
    window.translation_controller._run_snapshot = object()
    window.translation_controller._post_process_changed_during_run = True

    with pytest.raises(RuntimeError):
        window.translation_controller._begin_translation_task("single", ["a.srt"])

    assert window.translation_controller._run_snapshot is None
    assert replayed == [True]
    assert window.translation_controller._post_process_changed_during_run is False


def test_a_successful_snapshot_capture_does_not_replay_anything(
    translation_workspace, monkeypatch
):
    """正向对照：正常拿到快照时不该触发重排，也不该释放本次运行的快照。"""
    window = translation_workspace
    replayed = []
    monkeypatch.setattr(window.translation_controller, "_reformat_documents_for_post_process",
        lambda: replayed.append(True),
    )

    task, snapshot = window.translation_controller._begin_translation_task("single", ["a.srt"])

    try:
        assert task is not None and snapshot is not None
        assert replayed == []
    finally:
        window.translation_controller._translation_tasks.finish(
            task, controller_module.TaskOutcome.FAILED
        )
        window.translation_controller._translation_tasks.cleanup(task)


# --- 批次 8c：S7 页面与队列 P3 ------------------------------------------------


def test_the_same_media_in_a_different_letter_case_is_added_only_once(qtbot, tmp_path):
    """S7-6：abspath 不折叠大小写，同一个文件会进两次队并起两个 whisper-cli。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "Clip.wav"
    media.write_bytes(b"RIFF")
    lowered = str(media).lower()

    first = page._add_input_paths([str(media)], probe_metadata=False)
    second = page._add_input_paths([lowered], probe_metadata=False)

    assert len(first) == 1
    assert second == []
    assert page.input_list.count() == 1
    # 列表里存的仍是原始大小写：它会被传给子进程，也决定输出 SRT 的文件名。
    assert page.input_list.item(0).data(Qt.UserRole) == os.path.abspath(str(media))


def test_two_genuinely_different_media_files_are_both_added(qtbot, tmp_path):
    """正向对照：真正不同的两个文件不得被折叠成一个。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    first_media = tmp_path / "Clip.wav"
    second_media = tmp_path / "Clip2.wav"
    for path in (first_media, second_media):
        path.write_bytes(b"RIFF")

    added = page._add_input_paths(
        [str(first_media), str(second_media)], probe_metadata=False
    )

    assert len(added) == 2
    assert page.input_list.count() == 2


def test_a_running_job_blocks_the_same_media_in_a_different_case(qtbot, tmp_path):
    """S7-6：busy 判定同样要折叠大小写，否则同一文件会被起第二个进程。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media = tmp_path / "Clip.wav"
    media.write_bytes(b"RIFF")
    page._jobs = {object(): {"input": os.path.abspath(str(media)), "prefix": ""}}

    page._enqueue_pending_inputs([str(media).lower()])

    assert not page._pending_inputs


def test_an_unrelated_media_file_still_enqueues_while_another_job_runs(qtbot, tmp_path):
    """正向对照：别的文件照常入队，busy 判定不得变成「什么都不收」。"""
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    running = tmp_path / "Clip.wav"
    other = tmp_path / "Other.wav"
    for path in (running, other):
        path.write_bytes(b"RIFF")
    page._jobs = {object(): {"input": os.path.abspath(str(running)), "prefix": ""}}

    accepted = page._enqueue_pending_inputs([str(other)])

    assert accepted == [os.path.abspath(str(other))]


def test_failed_preset_switch_keeps_both_live_managers(
    isolated_main_window
):
    window = isolated_main_window
    preset = window._term_preset_catalog.create("损坏预设")
    preset.path.write_text('{"format":"subforge.terms"}', encoding="utf-8")
    original_glossary = window.glossary
    original_proper_nouns = window.proper_noun_manager

    assert not window._activate_term_preset(
        preset.id, persist=False, show_error=False
    )
    assert window.glossary is original_glossary
    assert window.proper_noun_manager is original_proper_nouns


def test_preset_management_buttons_persist_both_tables_and_delete_after_fallback(
    isolated_main_window, monkeypatch
):
    window = isolated_main_window
    window.glossary.set_items([Rule("Alice", "甲")])
    window.proper_noun_manager.set_items([ProperNounEntry("Bob", "乙", enable=False)])
    window.glossary.auto_save()
    window.proper_noun_manager.auto_save()
    window._sync_glossary_ui()
    window._sync_proper_noun_ui()
    original_snapshot = window.translation_controller._build_run_snapshot()
    default_path = window._term_preset_catalog.list()[0].path
    original_bytes = default_path.read_bytes()
    names = iter(["复制预设", "重命名预设", "空白预设"])
    monkeypatch.setattr(main_window_module, "ask_preset_name", lambda *args: next(names))
    monkeypatch.setattr(main_window_module, "ask", lambda *args, **kwargs: True)

    window.btn_term_preset_copy.click()
    copied_id = window._current_term_preset_id
    assert copied_id != "default"
    assert window.glossary.rules[0].source == "Alice"
    assert window.proper_noun_manager.entries[0].enable is False
    window.btn_term_preset_rename.click()
    assert window.term_preset_combo.currentText() == "重命名预设"
    window.glossary.set_items([Rule("Changed", "丙")])
    save_glossary_fixture(window.glossary)
    assert original_snapshot.glossary.rules[0].source == "Alice"
    assert default_path.read_bytes() == original_bytes

    window.btn_term_preset_create.click()
    assert window.glossary.rules == []
    assert window.proper_noun_manager.entries == []
    copied_index = next(
        i for i, preset in enumerate(window._term_preset_catalog.list())
        if preset.id == copied_id
    )
    window.term_preset_combo.setCurrentIndex(copied_index)
    assert window._current_term_preset_id == copied_id
    assert window.glossary.rules[0].source == "Changed"
    assert window.proper_noun_manager.entries[0].source == "Bob"
    window._save_ui_settings()
    assert window._activate_term_preset("default", persist=False)
    window._load_ui_settings()
    assert window._current_term_preset_id == copied_id

    delete = window._term_preset_catalog.delete
    def checked_delete(preset_id):
        assert window._current_term_preset_id == "default"
        assert window._settings_store.load()["current_term_preset_id"] == "default"
        delete(preset_id)
    monkeypatch.setattr(window._term_preset_catalog, "delete", checked_delete)
    window.btn_term_preset_delete.click()
    assert copied_id not in [p.id for p in window._term_preset_catalog.list()]
    assert default_path.read_bytes() == original_bytes

def test_preset_switch_persistence_failure_keeps_live_state(
    isolated_main_window, monkeypatch
):
    window = isolated_main_window
    preset = window._term_preset_catalog.create("无法持久化")
    original_glossary = window.glossary
    original_proper_nouns = window.proper_noun_manager
    original_save = window._settings_store.save
    monkeypatch.setattr(
        window._settings_store,
        "save",
        lambda _data: (_ for _ in ()).throw(OSError("disk full")),
    )

    try:
        assert not window._activate_term_preset(preset.id, show_error=False)
        assert window._current_term_preset_id == "default"
        assert window.glossary is original_glossary
        assert window.proper_noun_manager is original_proper_nouns
    finally:
        window._settings_store.save = original_save

def test_preset_switch_applies_both_tables_to_resume_without_changing_existing_text(
    isolated_main_window, tmp_path
):
    window = isolated_main_window
    path = _loaded_window(window, tmp_path)
    document = window.translation_controller._document_manager.get(path)
    document.set_translation(1, "已有译文", window.translation_controller._post_process_settings())
    existing = dict(document.translations)

    preset = window._term_preset_catalog.create("续译预设")
    tables = window._term_preset_catalog.open(preset.id)
    tables.glossary.set_items([Rule("how", "HOW")])
    save_glossary_fixture(tables.glossary)
    tables.proper_nouns.set_items([ProperNounEntry("Ada", "艾达")])
    tables.proper_nouns.auto_save()

    assert window._activate_term_preset(preset.id, persist=False)
    assert document.translations == existing

    snapshot = window.translation_controller._build_run_snapshot()
    task_input = window.translation_controller._task_input_for(
        path,
        selected_ids=document.untranslated_ids(),
    )

    assert task_input.selected_ids == (2, 3)
    assert task_input.existing_translations == existing
    assert task_input.subtitles[1].text == "HOW are you"
    assert [entry.source for entry in snapshot.proper_noun_manager.entries] == ["Ada"]
    assert document.translations == existing

def test_direct_preset_activation_is_rejected_while_task_is_active(
    isolated_main_window
):
    window = isolated_main_window
    preset = window._term_preset_catalog.create("不能中途切换")
    original_glossary = window.glossary
    original_proper_nouns = window.proper_noun_manager
    task = window.translation_controller._translation_tasks.try_start(
        "single", ["pending.srt"], {"pending.srt": 0}
    )
    assert task is not None

    try:
        assert not window._activate_term_preset(
            preset.id, persist=False, show_error=False
        )
        assert window._current_term_preset_id == "default"
        assert window.glossary is original_glossary
        assert window.proper_noun_manager is original_proper_nouns
    finally:
        window.translation_controller._translation_tasks.finish(task, "failed")
        window.translation_controller._translation_tasks.cleanup(task)

@pytest.mark.parametrize(
    "phase", ["preparing", "running", "stopping", "draining", "succeeded"]
)
def test_preset_controls_stay_disabled_during_translation_lifecycle(
    isolated_main_window, phase
):
    window = isolated_main_window
    preset = window._term_preset_catalog.create(f"阶段-{phase}")
    assert window._activate_term_preset(preset.id, persist=False)
    snapshot = window.translation_controller._build_run_snapshot()
    task = window.translation_controller._translation_tasks.try_start(
        "single", ["pending.srt"], {"pending.srt": 0}, snapshot=snapshot
    )
    assert task is not None
    if phase in {"running", "stopping"}:
        assert window.translation_controller._translation_tasks.mark_running(task)
    if phase == "stopping":
        assert window.translation_controller._translation_tasks.request_stop(task)
    elif phase == "draining":
        assert window.translation_controller._translation_tasks.begin_draining(task, "succeeded")
    elif phase == "succeeded":
        assert window.translation_controller._translation_tasks.finish(task, "succeeded")
    try:
        window.translation_controller._render_translation_capabilities()
        window._refresh_term_preset_controls()
        assert not window.term_preset_combo.isEnabled()
        assert not window.btn_term_preset_create.isEnabled()
        assert not window.btn_term_preset_copy.isEnabled()
        assert not window.btn_term_preset_rename.isEnabled()
        assert not window.btn_term_preset_delete.isEnabled()
    finally:
        if phase == "draining":
            window.translation_controller._translation_tasks.finish(task, "succeeded")
        elif phase != "succeeded":
            window.translation_controller._translation_tasks.finish(task, "failed")
        window.translation_controller._translation_tasks.cleanup(task)
