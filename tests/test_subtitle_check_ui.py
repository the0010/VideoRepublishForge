"""检查结果窗口与确认窗口的 UI 事务语义（计划 §4.1、§5、§14.4）。

* 三个页签，每个页签两个**独立**的添加按钮；
* 点「添加到…」不直接写库，必须经过确认窗口；
* 字段替换目标必填，专有名词目标允许为空；
* 拼写建议展示但**不自动选择**；
* 判重 key 是 ``trim + NFC + casefold(source)``，命中已有项时就地更新；
* 每次确认立即保存，关闭窗口不撤销已确认的条目。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PyQt5.QtWidgets import QDialog, QWidget
from qfluentwidgets import TabCloseButtonDisplayMode

import gui.main_window as main_window_module
from core.subtitle_checks.models import (
    DoubleWordResult,
    DuplicateCueResult,
    SpellingResult,
    SubtitleCheckReport,
)
from core.terms.matching import Rule
from core.terms.storage import TERMS_FORMAT, TERMS_SCHEMA_VERSION
from subforge_app.glossary_manager import GlossaryManager
from gui.main_window import MainWindow
from gui.subtitle_check_dialog import SubtitleCheckDialog
from gui.subtitle_check_model import (
    TAB_DOUBLE_WORDS,
    TAB_DUPLICATE_CUES,
    TAB_SPELLING,
    DoubleWordModel,
    DuplicateCueModel,
    SpellingModel,
)
from gui.term_confirmation_dialog import (
    TARGET_GLOSSARY,
    TARGET_PROPER_NOUN,
    TermConfirmation,
    TermConfirmationDialog,
)
from tests.support import TEST_QSETTINGS_ORG, test_qsettings as QSettings, discard_unsaved_glossary_fixture
from subforge_app.proper_noun_manager import ProperNounManager


def _report() -> SubtitleCheckReport:
    return SubtitleCheckReport(
        document_key="D:/movie.srt",
        document_digest="digest",
        duplicate_cues=(
            DuplicateCueResult(cue_id=1, text="Hello there"),
            DuplicateCueResult(cue_id=2, text="Hello there"),
        ),
        double_words=(DoubleWordResult(cue_id=3, text="the the cat", words=("the",)),),
        spelling=(
            SpellingResult(
                key="zzarro",
                first_surface="Zzarro",
                count=2,
                cue_ids=(4, 5),
                samples=("Zzarro arrives",),
                suggestions=("Zarro", "Bizarro"),
            ),
        ),
    )


@pytest.fixture
def managers(tmp_path):
    glossary = GlossaryManager(default_path=str(tmp_path / "unused_glossary.json"))
    proper_nouns = ProperNounManager(default_path=str(tmp_path / "unused_nouns.json"))
    return glossary, proper_nouns


# ---------------------------------------------------------------------------
# 页签与默认带入文本
# ---------------------------------------------------------------------------
def test_dialog_has_exactly_three_tabs_with_their_counts(qtbot, managers):
    dialog = SubtitleCheckDialog(_report(), *managers)
    qtbot.addWidget(dialog)

    assert set(dialog.tabs) == {TAB_DUPLICATE_CUES, TAB_DOUBLE_WORDS, TAB_SPELLING}
    assert dialog.tabs[TAB_DUPLICATE_CUES].model.rowCount() == 2
    assert dialog.tabs[TAB_DOUBLE_WORDS].model.rowCount() == 1
    assert dialog.tabs[TAB_SPELLING].model.rowCount() == 1
    dialog.close()


def test_tabs_have_no_close_button(qtbot, managers):
    """三个页签是固定的，不该画关闭按钮。

    TabBar 默认 ALWAYS 画 X，且自己不删页签、只发 tabCloseRequested；本窗口不接
    这个信号，所以那三个 X 点了没反应，还白占页签文字宽度。
    """
    dialog = SubtitleCheckDialog(_report(), *managers)
    qtbot.addWidget(dialog)

    # 窗口没 show，isVisible() 恒为 False，断言它等于什么都没测；这里看的是
    # 「显式 hide 过」这个状态——默认 ALWAYS 时关闭按钮不会被 hide。
    for index in range(dialog.tab_bar.count()):
        item = dialog.tab_bar.tabItem(index)
        assert item.closeButtonDisplayMode is TabCloseButtonDisplayMode.NEVER
        assert item.closeButton.isHidden() is True
    dialog.close()


def test_every_tab_offers_both_add_buttons(qtbot, managers):
    dialog = SubtitleCheckDialog(_report(), *managers)
    qtbot.addWidget(dialog)

    for tab in dialog.tabs.values():
        assert tab.btn_add_glossary.text() == "添加到字段替换"
        assert tab.btn_add_proper_noun.text() == "添加到专有名词表"
    dialog.close()


def test_add_buttons_stay_disabled_until_a_row_is_selected(qtbot, managers):
    dialog = SubtitleCheckDialog(_report(), *managers)
    qtbot.addWidget(dialog)
    tab = dialog.tabs[TAB_SPELLING]

    assert tab.btn_add_glossary.isEnabled() is False
    tab.table.selectRow(0)
    assert tab.btn_add_glossary.isEnabled() is True
    dialog.close()


def test_duplicate_cue_default_text_is_the_whole_line():
    model = DuplicateCueModel(_report().duplicate_cues)
    assert model.selection_at(0).text == "Hello there"


def test_double_word_default_text_is_the_repeated_word():
    model = DoubleWordModel(_report().double_words)
    assert model.selection_at(0).text == "the"


def test_spelling_default_text_is_the_unknown_token():
    model = SpellingModel(_report().spelling)
    selection = model.selection_at(0)
    assert selection.text == "Zzarro"
    assert selection.suggestions == ("Zarro", "Bizarro")


def test_selection_out_of_range_returns_nothing():
    assert SpellingModel(_report().spelling).selection_at(9) is None


# ---------------------------------------------------------------------------
# 确认窗口
# ---------------------------------------------------------------------------
def test_confirmation_dialog_prefills_the_default_text(qtbot, managers):
    glossary, _ = managers
    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "Zzarro", glossary)
    qtbot.addWidget(dialog)

    assert dialog.source_edit.text() == "Zzarro"
    assert dialog.target_edit.text() == ""
    dialog.close()


def test_suggestions_are_offered_but_never_auto_selected(qtbot, managers):
    glossary, _ = managers
    dialog = TermConfirmationDialog(
        TARGET_GLOSSARY, "Zzarro", glossary, suggestions=("Zarro", "Bizarro")
    )
    qtbot.addWidget(dialog)

    assert dialog.suggestion_combo is not None
    assert dialog.suggestion_combo.currentIndex() == 0
    assert dialog.suggestion_combo.currentText() != "Zarro"
    assert dialog.target_edit.text() == "", "建议不得自动填进目标文本"
    dialog.close()


def test_picking_a_suggestion_fills_the_target(qtbot, managers):
    glossary, _ = managers
    dialog = TermConfirmationDialog(
        TARGET_GLOSSARY, "Zzarro", glossary, suggestions=("Zarro",)
    )
    qtbot.addWidget(dialog)

    dialog.suggestion_combo.setCurrentIndex(1)
    assert dialog.target_edit.text() == "Zarro"
    dialog.close()


def test_glossary_target_is_required(qtbot, managers):
    glossary, _ = managers
    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "Zzarro", glossary)
    qtbot.addWidget(dialog)

    assert dialog.btn_ok.isEnabled() is False
    dialog.target_edit.setText("Zarro")
    assert dialog.btn_ok.isEnabled() is True
    dialog.close()


def test_proper_noun_target_may_be_empty(qtbot, managers):
    _, proper_nouns = managers
    dialog = TermConfirmationDialog(TARGET_PROPER_NOUN, "Zzarro", proper_nouns)
    qtbot.addWidget(dialog)

    assert dialog.btn_ok.isEnabled() is True, "空目标表示「是专名但未指定译名」"
    dialog._on_ok()
    assert dialog.confirmation().target == ""
    dialog.close()


def test_an_empty_source_can_never_be_saved(qtbot, managers):
    glossary, _ = managers
    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "   ", glossary)
    qtbot.addWidget(dialog)

    dialog.target_edit.setText("Zarro")
    assert dialog.btn_ok.isEnabled() is False
    dialog.close()


@pytest.mark.parametrize("typed", ["Zzarro", "zzarro", "  Zzarro  "])
def test_normalized_duplicate_detection_offers_an_update(qtbot, managers, typed):
    glossary, _ = managers
    glossary.set_items([Rule("Zzarro", "旧译")])

    dialog = TermConfirmationDialog(TARGET_GLOSSARY, typed, glossary)
    qtbot.addWidget(dialog)

    assert dialog._existing_index == 0
    assert "已存在" in dialog.existing_label.text()
    assert "旧译" in dialog.existing_label.text()
    assert dialog.btn_ok.text() == "更新已有项"
    dialog.close()


def test_a_new_source_shows_no_duplicate_warning(qtbot, managers):
    glossary, _ = managers
    glossary.set_items([Rule("Zzarro", "旧译")])

    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "Qqxx", glossary)
    qtbot.addWidget(dialog)

    assert dialog._existing_index == -1
    assert dialog.existing_label.text() == ""
    assert dialog.btn_ok.text() == "保存"
    dialog.close()


def test_confirmation_reports_whether_it_updated_an_existing_row(qtbot, managers):
    glossary, _ = managers
    glossary.set_items([Rule("Zzarro", "旧译")])

    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "zzarro", glossary)
    qtbot.addWidget(dialog)
    dialog.target_edit.setText("新译")
    dialog._on_ok()

    confirmation = dialog.confirmation()
    assert confirmation.updated_existing is True
    assert (confirmation.source, confirmation.target) == ("zzarro", "新译")
    dialog.close()


def test_cancelling_produces_no_confirmation(qtbot, managers):
    glossary, _ = managers
    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "Zzarro", glossary)
    qtbot.addWidget(dialog)
    dialog.reject()

    assert dialog.confirmation() is None
    dialog.close()


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
def _accept_with(monkeypatch, target: str):
    """让确认窗口自动以 ``target`` 确认，免去手工交互。"""

    def fake_exec(self):
        self.target_edit.setText(target)
        self._on_ok()
        return (
            QDialog.DialogCode.Accepted
            if self.result() == QDialog.Accepted
            else (QDialog.DialogCode.Rejected)
        )

    monkeypatch.setattr(TermConfirmationDialog, "exec", fake_exec)


def _canonical(tmp_path: Path, section: str) -> list:
    path = tmp_path / "terms.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get(section, [])


def test_each_confirmation_is_saved_immediately(qtbot, monkeypatch, tmp_path):
    glossary = GlossaryManager()
    proper_nouns = ProperNounManager()
    _accept_with(monkeypatch, "Zarro")

    dialog = SubtitleCheckDialog(_report(), glossary, proper_nouns)
    qtbot.addWidget(dialog)
    tab = dialog.tabs[TAB_SPELLING]
    tab.table.selectRow(0)
    tab._add(TARGET_GLOSSARY)

    assert [(r.source, r.target) for r in glossary.rules] == [("Zzarro", "Zarro")]
    assert [e["source"] for e in _canonical(tmp_path, "glossary")] == ["Zzarro"]
    assert len(dialog.confirmations) == 1
    dialog.close()


def test_updating_an_existing_rule_keeps_its_position(qtbot, monkeypatch, tmp_path):
    """顺序参与级联，把更新过的规则挪到末尾会改变翻译结果。"""
    glossary = GlossaryManager()
    glossary.set_items([Rule("Zzarro", "旧译"), Rule("Qqxx", "奇")])
    glossary.auto_save()
    _accept_with(monkeypatch, "新译")

    dialog = SubtitleCheckDialog(_report(), glossary, ProperNounManager())
    qtbot.addWidget(dialog)
    tab = dialog.tabs[TAB_SPELLING]
    tab.table.selectRow(0)
    tab._add(TARGET_GLOSSARY)

    assert [(r.source, r.target) for r in glossary.rules] == [
        ("Zzarro", "新译"),
        ("Qqxx", "奇"),
    ]
    dialog.close()


def test_adding_to_the_proper_noun_table_does_not_touch_the_glossary(
    qtbot, monkeypatch, tmp_path
):
    glossary = GlossaryManager()
    proper_nouns = ProperNounManager()
    _accept_with(monkeypatch, "")

    dialog = SubtitleCheckDialog(_report(), glossary, proper_nouns)
    qtbot.addWidget(dialog)
    tab = dialog.tabs[TAB_DUPLICATE_CUES]
    tab.table.selectRow(0)
    tab._add(TARGET_PROPER_NOUN)

    assert [e.source for e in proper_nouns.entries] == ["Hello there"]
    assert glossary.rules == []
    dialog.close()


def test_a_manager_that_failed_to_load_is_never_written_back(
    qtbot, monkeypatch, tmp_path
):
    glossary = GlossaryManager()
    glossary._auto_load_failed = True
    _accept_with(monkeypatch, "Zarro")

    dialog = SubtitleCheckDialog(_report(), glossary, ProperNounManager())
    qtbot.addWidget(dialog)
    tab = dialog.tabs[TAB_SPELLING]
    tab.table.selectRow(0)
    tab._add(TARGET_GLOSSARY)

    assert glossary.rules == []
    assert dialog.confirmations == []
    dialog.close()


def test_suggestions_are_computed_only_for_the_row_the_user_opens(
    qtbot, monkeypatch, managers
):
    """建议按需算：只算用户点开的那个词，且同一个词只算一次。

    Hunspell 出建议比查词慢两个数量级，扫描阶段把整表都算一遍正是这个功能
    点下去就没反应的原因，所以报告里不再带建议。
    """
    asked: list[str] = []

    class RecordingWordLists:
        def suggest(self, word: str, limit: int = 8):
            asked.append(word)
            return ("Zarro",)

    report = _report()
    lazy_report = SubtitleCheckReport(
        document_key=report.document_key,
        document_digest=report.document_digest,
        spelling=(
            SpellingResult(key="zzarro", first_surface="Zzarro", count=1, cue_ids=(4,)),
        ),
    )
    seen: list[tuple] = []
    monkeypatch.setattr(
        TermConfirmationDialog,
        "exec",
        lambda self: (
            seen.append(tuple(self._suggestions)) or QDialog.DialogCode.Rejected
        ),
    )

    dialog = SubtitleCheckDialog(
        lazy_report, *managers, word_lists=RecordingWordLists()
    )
    qtbot.addWidget(dialog)
    assert asked == [], "打开窗口本身不该触发任何建议计算"

    tab = dialog.tabs[TAB_SPELLING]
    tab.table.selectRow(0)
    tab._add(TARGET_GLOSSARY)
    tab._add(TARGET_PROPER_NOUN)

    assert asked == ["Zzarro"], "同一个词第二次打开应命中缓存"
    assert seen == [("Zarro",), ("Zarro",)]
    dialog.close()


def test_a_terms_changed_callback_fires_per_confirmation(qtbot, monkeypatch, tmp_path):
    changed = []
    _accept_with(monkeypatch, "Zarro")

    dialog = SubtitleCheckDialog(
        _report(),
        GlossaryManager(),
        ProperNounManager(),
        on_terms_changed=changed.append,
    )
    qtbot.addWidget(dialog)
    tab = dialog.tabs[TAB_SPELLING]
    tab.table.selectRow(0)
    tab._add(TARGET_GLOSSARY)

    assert changed == [TARGET_GLOSSARY]
    dialog.close()


@pytest.mark.parametrize(
    "initial, confirmation",
    [
        ([Rule("Keep", "保留")], TermConfirmation(TARGET_GLOSSARY, "NewTerm", "新词", False)),
        ([Rule("Keep", "旧值")], TermConfirmation(TARGET_GLOSSARY, "keep", "新值", True)),
    ],
)
def test_failed_confirmation_save_rolls_the_manager_back(
    qtbot, monkeypatch, initial, confirmation
):
    """新增和就地更新都必须与失败的磁盘事务一起回滚。"""
    manager = GlossaryManager()
    monkeypatch.setattr("gui.common_word_warning.exec_modal", lambda *args: QDialog.Accepted)
    manager.set_items(initial)
    before = [(rule.source, rule.target, rule.enable) for rule in manager.rules]
    observed_before_failure = []
    changed = []

    def fail_save():
        observed_before_failure.append(
            [(rule.source, rule.target, rule.enable) for rule in manager.rules]
        )
        raise OSError("disk full")

    monkeypatch.setattr(manager, "auto_save", fail_save)
    monkeypatch.setattr("gui.subtitle_check_dialog.InfoBar.error", lambda **_kwargs: None)
    dialog = SubtitleCheckDialog(
        _report(), manager, ProperNounManager(), on_terms_changed=changed.append
    )
    qtbot.addWidget(dialog)

    dialog._commit(confirmation, manager)

    assert observed_before_failure, "正向对照：upsert 必须先真实修改 manager 再尝试保存"
    assert observed_before_failure[0] != before
    assert [(rule.source, rule.target, rule.enable) for rule in manager.rules] == before
    assert dialog.confirmations == []
    assert changed == []
    dialog.close()


# ---------------------------------------------------------------------------
# 主窗口入口
# ---------------------------------------------------------------------------
@pytest.fixture
def window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "subforge_app.user_settings._LEGACY_SETTINGS_PATH", tmp_path / "ui.json"
    )
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "MainWindowTest")
    QSettings("SubForgeTest", "MainWindowTest").clear()
    instance = MainWindow()
    qtbot.addWidget(instance, before_close_func=discard_unsaved_glossary_fixture)
    yield instance
    discard_unsaved_glossary_fixture(instance)
    instance.close()


def test_the_entry_is_named_after_the_local_check(window):
    assert window.btn_check_subtitles.text() == "检查字幕与人名..."


def test_a_freshly_opened_srt_is_checkable_without_translating(
    window, monkeypatch, tmp_path
):
    """刚打开的 SRT 就该能检查，不必先点"开始翻译"。

    ``QFileDialog`` 在 Windows 上返回正斜杠路径，而 ``DocumentManager`` 用
    ``Path.resolve()`` 做 key。两者不一致时按路径取文档一律落空，入口只会
    反复报"当前文件没有可检查的字幕"——直到翻译流程把文档塞回 ``_document``。
    """
    srt = tmp_path / "movie.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n", encoding="utf-8"
    )
    dialog_path = str(srt).replace("\\", "/")
    monkeypatch.setattr(
        main_window_module.FileDialog,
        "getOpenFileNames",
        staticmethod(lambda *args, **kwargs: ([dialog_path], "")),
    )

    window.translation_controller._on_browse()

    assert window.translation_controller._document is not None
    snapshot = window._subtitle_snapshot_for(window.translation_controller._document_manager.active_path or "")
    assert snapshot is not None
    assert snapshot.cue_count == 1


def test_clicking_the_entry_again_stops_a_running_check(window, monkeypatch):
    """检查跑在后台线程里，入口本身必须能收手。

    否则用户对着一个只会转圈的按钮，除了杀进程没有别的办法。
    """
    stopped: list[bool] = []

    class RunningCheck:
        def isRunning(self):
            return True

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(window, "_log", lambda message: None)
    window._check_worker = RunningCheck()
    try:
        window._on_check_subtitles()
    finally:
        window._check_worker = None

    assert stopped == [True]


def test_the_entry_needs_no_api_configuration(window, monkeypatch):
    """纯本地检查：没有 API 配置也不该被拦下，只该提示"先选文件"。"""
    logs: list[str] = []
    monkeypatch.setattr(window, "_log", logs.append)
    assert window.translation_controller._document_manager.active_path is None

    window._on_check_subtitles()

    assert window._check_worker is None
    assert not any("API" in message for message in logs)


def test_terms_changed_during_translation_defers_the_refresh(window, monkeypatch):
    refreshed = []
    monkeypatch.setattr(window.translation_controller, "_translation_in_flight", lambda: True)
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(1)
    )
    monkeypatch.setattr(window, "_log", lambda message: None)

    window._on_terms_changed(TARGET_GLOSSARY)

    assert window.translation_controller._pending_term_refresh is True
    assert refreshed == [], "在途批次用的是冻结快照，中途刷新会让结果对不上行"


def test_terms_changed_while_idle_refreshes_immediately(window, monkeypatch):
    refreshed = []
    monkeypatch.setattr(window.translation_controller, "_translation_in_flight", lambda: False)
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(1)
    )

    window._on_terms_changed(TARGET_GLOSSARY)

    assert refreshed == [1]


def test_settings_glossary_import_refreshes_every_open_document(
    window, monkeypatch, tmp_path
):
    first = tmp_path / "first.srt"
    second = tmp_path / "second.srt"
    content = "1\n00:00:01,000 --> 00:00:02,000\nWembuu arrives\n\n"
    first.write_text(content, encoding="utf-8")
    second.write_text(content, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(first), str(second)])
    imported = tmp_path / "imported-terms.json"
    imported.write_text(
        json.dumps(
            {
                "format": TERMS_FORMAT,
                "schema_version": TERMS_SCHEMA_VERSION,
                "glossary": [
                    {"source": "Wembuu", "target": "Wembu", "enable": True}
                ],
                "proper_nouns": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        main_window_module.FileDialog,
        "getOpenFileName",
        staticmethod(lambda *args, **kwargs: (str(imported), "")),
    )

    window._on_import_glossary()

    for path in (first, second):
        document = window.translation_controller._document_manager.get(str(path.resolve()))
        assert document.subtitles[0].text == "Wembu arrives"


def test_settings_glossary_import_save_failure_rolls_everything_back(
    window, monkeypatch, tmp_path
):
    subtitle = tmp_path / "movie.srt"
    subtitle.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nWembuu arrives\n\n",
        encoding="utf-8",
    )
    window.translation_controller._add_batch_file_paths([str(subtitle)])
    window.glossary.set_items([Rule("Keep", "Kept")])
    window._sync_glossary_ui()
    imported = tmp_path / "imported-terms.json"
    imported.write_text(
        json.dumps(
            {
                "format": TERMS_FORMAT,
                "schema_version": TERMS_SCHEMA_VERSION,
                "glossary": [
                    {"source": "Wembuu", "target": "Wembu", "enable": True}
                ],
                "proper_nouns": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        main_window_module.FileDialog,
        "getOpenFileName",
        staticmethod(lambda *args, **kwargs: (str(imported), "")),
    )
    real_auto_save = window.glossary.auto_save
    save_attempts = []

    def fail_once():
        save_attempts.append(True)
        if len(save_attempts) == 1:
            raise OSError("disk full")
        return real_auto_save()

    monkeypatch.setattr(window.glossary, "auto_save", fail_once)
    errors = []
    monkeypatch.setattr(
        main_window_module.InfoBar, "error", lambda **kwargs: errors.append(kwargs)
    )
    refreshed = []
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(True)
    )
    document = window.translation_controller._document_manager.get(str(subtitle.resolve()))
    before_text = document.subtitles[0].text
    before_count = window.glossary_count_label.text()

    window._on_import_glossary()

    assert [(rule.source, rule.target) for rule in window.glossary.rules] == [
        ("Keep", "Kept")
    ]
    assert window.glossary_count_label.text() == before_count
    assert document.subtitles[0].text == before_text
    assert refreshed == []
    assert errors and errors[0]["title"] == "保存失败"


def test_settings_glossary_manage_defers_refresh_during_translation(
    window, monkeypatch
):
    class AcceptedGlossaryDialog:
        Accepted = QDialog.Accepted

        def __init__(self, glossary, *_args, **_kwargs):
            glossary.set_items([Rule("Wembuu", "Wembu")])

        def exec(self):
            return self.Accepted

    refreshed = []
    monkeypatch.setattr(main_window_module, "GlossaryDialog", AcceptedGlossaryDialog)
    monkeypatch.setattr(window.translation_controller, "_translation_in_flight", lambda: True)
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(True)
    )

    window._on_manage_glossary()

    assert window.translation_controller._pending_term_refresh is True
    assert refreshed == []


def test_settings_glossary_manage_save_failure_rolls_everything_back(
    window, monkeypatch, tmp_path
):
    subtitle = tmp_path / "movie.srt"
    subtitle.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nWembuu arrives\n\n",
        encoding="utf-8",
    )
    window.translation_controller._add_batch_file_paths([str(subtitle)])
    window.glossary.set_items([Rule("Keep", "Kept")])
    window._sync_glossary_ui()

    class AcceptedGlossaryDialog:
        Accepted = QDialog.Accepted

        def __init__(self, glossary, *_args, **_kwargs):
            glossary.set_items([Rule("Wembuu", "Wembu")])

        def exec(self):
            return self.Accepted

    monkeypatch.setattr(main_window_module, "GlossaryDialog", AcceptedGlossaryDialog)
    real_auto_save = window.glossary.auto_save
    save_attempts = []

    def fail_once():
        save_attempts.append(True)
        if len(save_attempts) == 1:
            raise OSError("disk full")
        return real_auto_save()

    monkeypatch.setattr(window.glossary, "auto_save", fail_once)
    errors = []
    monkeypatch.setattr(
        main_window_module.InfoBar, "error", lambda **kwargs: errors.append(kwargs)
    )
    refreshed = []
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(True)
    )
    document = window.translation_controller._document_manager.get(str(subtitle.resolve()))
    before_text = document.subtitles[0].text
    before_count = window.glossary_count_label.text()

    window._on_manage_glossary()

    assert [(rule.source, rule.target) for rule in window.glossary.rules] == [
        ("Keep", "Kept")
    ]
    assert window.glossary_count_label.text() == before_count
    assert document.subtitles[0].text == before_text
    assert refreshed == []
    assert errors and errors[0]["title"] == "保存失败"


def test_a_proper_noun_change_never_reprocesses_the_document(window, monkeypatch):
    refreshed = []
    monkeypatch.setattr(window.translation_controller, "_translation_in_flight", lambda: False)
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(1)
    )

    window._on_terms_changed(TARGET_PROPER_NOUN)

    assert refreshed == [], "专有名词表不参与源文本替换"


def test_the_deferred_refresh_is_flushed_once_translation_ends(window, monkeypatch):
    refreshed = []
    window.translation_controller._pending_term_refresh = True
    monkeypatch.setattr(window.translation_controller, "_translation_in_flight", lambda: False)
    monkeypatch.setattr(window.translation_controller, "_refresh_documents_for_terms", lambda: refreshed.append(1)
    )

    window.translation_controller._flush_pending_term_refresh()

    assert refreshed == [1]


# ---------------------------------------------------------------------------
# 术语与字幕检查并入设置页（任务 B）
# ---------------------------------------------------------------------------
def test_the_terms_controls_now_live_in_the_settings_page(window):
    """术语管理配置的是提示词与词典，是设置而不是一块工作区。"""
    assert not hasattr(window, "terms_page")
    assert "termsInterface" not in window.navigationInterface.items
    for control in (
        window.btn_import_glossary,
        window.btn_manage_glossary,
        window.btn_check_subtitles,
        window.glossary_count_label,
        window.chk_use_glossary,
        window.radio_prompt_only,
        window.radio_replace_only,
        window.radio_pre_prompt_post,
        window.chk_glossary_force_all,
        window.glossary_similarity_spin,
        window.glossary_min_chars_spin,
        window.btn_import_proper_noun,
        window.btn_manage_proper_noun,
        window.proper_noun_count_label,
        window.chk_use_proper_nouns,
        window.chk_proper_noun_force_all,
        window.proper_noun_similarity_spin,
        window.proper_noun_min_chars_spin,
    ):
        assert window.settings_page.isAncestorOf(control)

    terms_tab = window.settings_page.findChild(QWidget, "terms")
    postprocess_tab = window.settings_page.findChild(QWidget, "postprocess")
    assert not terms_tab.isAncestorOf(window.btn_check_subtitles)
    assert postprocess_tab.isAncestorOf(window.btn_check_subtitles)


def test_proper_noun_prompt_controls_have_independent_ranges_and_toggle(window):
    assert window.proper_noun_similarity_spin.minimum() == 0
    assert window.proper_noun_similarity_spin.maximum() == 100
    assert window.proper_noun_similarity_spin.suffix() == "%"
    assert window.proper_noun_min_chars_spin.minimum() == 0
    assert window.proper_noun_min_chars_spin.maximum() == 50
    assert "专有名词" in window.proper_noun_similarity_spin.accessibleName()
    assert "专有名词" in window.proper_noun_min_chars_spin.accessibleName()

    window.proper_noun_similarity_spin.setValue(75)
    window.proper_noun_min_chars_spin.setValue(3)
    window.chk_proper_noun_force_all.setChecked(True)
    assert not window.proper_noun_similarity_spin.isEnabled()
    assert not window.proper_noun_min_chars_spin.isEnabled()
    assert window.proper_noun_similarity_spin.value() == 75
    assert window.proper_noun_min_chars_spin.value() == 3

    window.chk_proper_noun_force_all.setChecked(False)
    assert window.proper_noun_similarity_spin.isEnabled()
    assert window.proper_noun_min_chars_spin.isEnabled()


def test_the_replacement_modes_stay_mutually_exclusive(window):
    """三个单选挪进同一张卡后仍要共享一个父控件，否则会变成三个独立开关。"""
    window.radio_prompt_only.setChecked(True)

    assert window.radio_prompt_only.isChecked()
    assert not window.radio_replace_only.isChecked()
    assert not window.radio_pre_prompt_post.isChecked()


# ---------------------------------------------------------------------------
# 拼写词典多选（任务 A 的 UI 侧）
# ---------------------------------------------------------------------------
#: 只做发现与勾选语义的用例不加载词典本体，因此配对文件只需存在且形状合法。
_MINIMAL_AFF = "SET UTF-8\n"


def _write_dictionary(directory: Path, dictionary_id: str, words: tuple) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{dictionary_id}.aff").write_text(_MINIMAL_AFF, encoding="utf-8")
    (directory / f"{dictionary_id}.dic").write_text(
        "".join([f"{len(words)}\n", *(f"{word}\n" for word in words)]),
        encoding="utf-8",
    )


@pytest.fixture
def two_dictionaries(monkeypatch, tmp_path):
    """自备两套词典，别指望环境里恰好有。

    ``tests/conftest.py`` 把 ``local_data_paths.DICTIONARIES_DIR`` 改指一个每进程
    新建的空临时目录，``discover_hunspell()`` 于是只可能引导出内置 en_US 一套。
    多选语义的用例原先写的是 ``if len(boxes) < 2: pytest.skip("这台机器…")``，
    在**任何**机器上都恒定跳过，覆盖为零。这个夹具把「有两套词典」变成用例
    自己准备的前置条件。
    """
    from core.subtitle_checks import dictionaries as dictionaries_module

    directory = tmp_path / "dictionaries"
    _write_dictionary(directory, "en_US", ("color", "theater"))
    _write_dictionary(directory, "en_GB", ("colour", "theatre"))
    # ``dictionaries`` 按值 import 了这个路径，改模块属性才生效。
    monkeypatch.setattr(dictionaries_module, "DICTIONARIES_DIR", directory)

    candidates, _ = dictionaries_module.discover_hunspell()
    assert [candidate.dictionary_id for candidate in candidates] == ["en_GB", "en_US"], (
        "夹具没能让发现返回两套词典，后面的用例会退化成单套"
    )
    return directory


@pytest.fixture
def multi_dictionary_window(two_dictionaries, window):
    """两套词典就位**之后**才构造主窗口——复选框是在构造期建的。"""
    assert len(window.spell_dictionary_checks) == 2
    return window


def test_the_dictionary_choices_come_from_installed_discovery(window):
    """候选同时包含 legacy 镜像和组件管理器中的活动安装。"""
    from core.subtitle_checks import discover_hunspell

    candidates, _ = discover_hunspell()
    boxes = window.spell_dictionary_checks

    assert list(boxes) == [c.dictionary_id for c in candidates]
    assert all(isinstance(name, str) for name in boxes)


def test_enabling_a_second_dictionary_reaches_the_next_check(multi_dictionary_window):
    window = multi_dictionary_window
    boxes = window.spell_dictionary_checks
    assert list(boxes) == ["en_GB", "en_US"]

    # 故意按复选框排列的**反序**勾选，才能证明下面的顺序不是勾选先后决定的。
    for name in reversed(list(boxes)):
        boxes[name].setChecked(True)

    assert set(window._spell_dictionary_ids()) == set(boxes)
    # 顺序跟着复选框排列走，也就是词典目录的文件名排序，与勾选先后无关。
    assert list(window._spell_dictionary_ids()) == list(boxes)


def test_unchecking_the_last_dictionary_falls_back_instead_of_disabling_spelling(
    window,
):
    """零词典等于悄悄关掉拼写检查：检查照跑，却一个错都报不出来。"""
    boxes = window.spell_dictionary_checks
    if not boxes:
        pytest.skip("这台机器没有本地词典镜像")

    for box in boxes.values():
        box.setChecked(False)

    assert window._spell_dictionary_ids() == ("en_US",)
    assert boxes["en_US"].isChecked()


def test_the_dictionary_selection_survives_a_save_and_reload(multi_dictionary_window):
    window = multi_dictionary_window
    boxes = window.spell_dictionary_checks
    picked = list(boxes)[:2]
    assert len(picked) == 2, "少于两套词典时这条用例守不住任何多选语义"

    for name, box in boxes.items():
        box.setChecked(name in picked)
    window._save_ui_settings()

    stored = window._settings_store.load()["spell_dictionary_ids"]
    assert stored == picked

    for box in boxes.values():
        box.setChecked(False)
    window._apply_spell_dictionary_ids(stored)

    assert list(window._spell_dictionary_ids()) == picked


def test_the_selection_is_frozen_into_the_worker(window, monkeypatch, tmp_path):
    """词典组合在任务开始时冻结，检查途中改设置不该影响这一次的结果。"""
    from gui.worker import SubtitleCheckWorker

    boxes = window.spell_dictionary_checks
    if not boxes:
        pytest.skip("这台机器没有本地词典镜像")
    # 先勾上想要的那套再取消其余：反过来会在中途撞上「至少保留一套」的兜底。
    target = list(boxes)[-1]
    boxes[target].setChecked(True)
    for name, box in boxes.items():
        if name != target:
            box.setChecked(False)

    srt = tmp_path / "movie.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n", encoding="utf-8"
    )
    dialog_path = str(srt).replace("\\", "/")
    monkeypatch.setattr(
        main_window_module.FileDialog,
        "getOpenFileNames",
        staticmethod(lambda *args, **kwargs: ([dialog_path], "")),
    )
    monkeypatch.setattr(window, "_log", lambda message: None)
    window.translation_controller._on_browse()

    created: list[SubtitleCheckWorker] = []

    class FakeWorker(SubtitleCheckWorker):
        def start(self):  # 不真的开线程：这里只关心构造参数
            created.append(self)

    monkeypatch.setattr(main_window_module, "SubtitleCheckWorker", FakeWorker)
    window._on_check_subtitles()
    window._check_worker = None

    assert created, "入口没有创建 worker"
    assert created[0].dictionary_ids == (target,)


def test_an_empty_mirror_directory_degrades_to_a_readable_hint(qtbot, monkeypatch):
    """镜像目录为空时不能崩，也不能只留一张空白卡。"""
    import gui.pages.terms_page as terms_module
    from PyQt5.QtWidgets import QLabel

    monkeypatch.setattr(terms_module, "discover_hunspell", lambda: ((), ()))

    class Stub:
        def _cap_button(self, button, width=150):
            return button

        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    stub = Stub()
    card = terms_module._build_dictionary_card(stub)
    qtbot.addWidget(card)

    assert stub.spell_dictionary_checks == {}
    hints = [
        label.text()
        for label in card.findChildren(QLabel)
        if "工具与组件" in label.text()
    ]
    assert hints, "空状态没有告诉用户词典该放在哪儿"
    assert card.contentLabel.text().strip()


def test_non_english_dictionary_is_available_but_not_checked_by_default(
    qtbot, monkeypatch
):
    import gui.pages.terms_page as terms_module
    from core.subtitle_checks.dictionaries import HunspellCandidate

    root = Path("C:/fake")
    candidates = (
        HunspellCandidate("en_US", root / "en_US.dic", root / "en_US.aff"),
        HunspellCandidate("fr", root / "fr.dic", root / "fr.aff"),
    )
    monkeypatch.setattr(terms_module, "discover_hunspell", lambda: (candidates, ()))

    class Stub:
        def _cap_button(self, button, width=150):
            return button

        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    stub = Stub()
    card = terms_module._build_dictionary_card(stub)
    qtbot.addWidget(card)

    assert stub.spell_dictionary_checks["en_US"].isChecked()
    assert not stub.spell_dictionary_checks["fr"].isChecked()


def test_hunspell_install_signal_refreshes_choices_without_enabling_the_new_one(
    window, monkeypatch
):
    import gui.pages.terms_page as terms_module
    from core.subtitle_checks.dictionaries import HunspellCandidate

    root = Path("C:/fake")
    en_us = HunspellCandidate("en_US", root / "en_US.dic", root / "en_US.aff")
    newly_installed = HunspellCandidate(
        "zz_NEW", root / "zz_NEW.dic", root / "zz_NEW.aff"
    )
    monkeypatch.setattr(terms_module, "discover_hunspell", lambda: ((en_us,), ()))
    terms_module.refresh_hunspell_dictionary_controls(window)
    assert window.spell_dictionary_checks["en_US"].isChecked()

    monkeypatch.setattr(
        terms_module,
        "discover_hunspell",
        lambda: ((en_us, newly_installed), ()),
    )
    window.settings_page.components_page.component_installed.emit("hunspell:zz_NEW")

    assert list(window.spell_dictionary_checks) == ["en_US", "zz_NEW"]
    assert window.spell_dictionary_checks["en_US"].isChecked()
    assert not window.spell_dictionary_checks["zz_NEW"].isChecked()


def test_dictionary_refresh_cleans_old_signals_and_does_not_reconnect_twice(
    qtbot, monkeypatch
):
    import gui.pages.terms_page as terms_module
    from core.subtitle_checks.dictionaries import HunspellCandidate

    root = Path("C:/fake")
    candidates = (
        HunspellCandidate("en_US", root / "en_US.dic", root / "en_US.aff"),
        HunspellCandidate("fr", root / "fr.dic", root / "fr.aff"),
    )
    monkeypatch.setattr(terms_module, "discover_hunspell", lambda: (candidates, ()))

    class Stub:
        def __init__(self):
            self._spell_dictionary_preference = ["en_US"]
            self.toggles = []

        def _on_spell_dictionary_toggled(self, name, checked):
            self.toggles.append((name, checked))

    stub = Stub()
    card = terms_module._build_dictionary_card(stub)
    qtbot.addWidget(card)
    old_fr = stub.spell_dictionary_checks["fr"]

    terms_module.refresh_hunspell_dictionary_controls(stub)
    terms_module.refresh_hunspell_dictionary_controls(stub)
    old_fr.setChecked(True)
    stub.spell_dictionary_checks["fr"].setChecked(True)

    assert stub.toggles == [("fr", True)]


def test_dictionary_refresh_from_empty_prefers_en_us_and_keeps_preference(
    qtbot, monkeypatch
):
    import gui.pages.terms_page as terms_module
    from core.subtitle_checks.dictionaries import HunspellCandidate

    discovered = [()]
    monkeypatch.setattr(terms_module, "discover_hunspell", lambda: (discovered[0], ()))

    class Stub:
        def __init__(self):
            self._spell_dictionary_preference = ["fr"]

        def _on_spell_dictionary_toggled(self, _name, _checked):
            pass

    stub = Stub()
    card = terms_module._build_dictionary_card(stub)
    qtbot.addWidget(card)
    root = Path("C:/fake")
    discovered[0] = (
        HunspellCandidate("fr", root / "fr.dic", root / "fr.aff"),
        HunspellCandidate("en_US", root / "en_US.dic", root / "en_US.aff"),
    )

    terms_module.refresh_hunspell_dictionary_controls(stub)

    assert stub.spell_dictionary_checks["en_US"].isChecked()
    assert not stub.spell_dictionary_checks["fr"].isChecked()
    assert stub._spell_dictionary_preference == ["fr"]


def test_non_english_install_from_empty_is_not_automatically_enabled(
    qtbot, monkeypatch
):
    import gui.pages.terms_page as terms_module
    from core.subtitle_checks.dictionaries import HunspellCandidate

    discovered = [()]
    monkeypatch.setattr(terms_module, "discover_hunspell", lambda: (discovered[0], ()))

    class Stub:
        def __init__(self):
            self._spell_dictionary_preference = ["en_US"]

        def _on_spell_dictionary_toggled(self, _name, _checked):
            pass

    stub = Stub()
    card = terms_module._build_dictionary_card(stub)
    qtbot.addWidget(card)
    root = Path("C:/fake")
    discovered[0] = (HunspellCandidate("fr", root / "fr.dic", root / "fr.aff"),)

    terms_module.refresh_hunspell_dictionary_controls(stub)

    assert not stub.spell_dictionary_checks["fr"].isChecked()
    assert stub._spell_dictionary_preference == ["en_US"]
