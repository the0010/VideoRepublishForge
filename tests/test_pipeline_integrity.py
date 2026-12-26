"""End-to-end integrity regressions for 字幕翻译 + 术语管理 + 本地字幕检查.

Every test here reproduced a concrete data-loss / state-ownership defect
before the accompanying fix landed.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

import gui.main_window as main_window_module
import gui.translation_workspace_controller as controller_module
from PyQt5.QtCore import Qt
from core.llm.types import APIConfig, APIError, RequestOptions, TranslationStoppedError
from core.subtitle_checks import EMPTY_WORD_LISTS
from core.subtitle_checks.models import (
    SpellingResult,
    SubtitleCheckReport,
    SubtitleCue,
    SubtitleSnapshot,
)
from core.subtitles.model import TranslationInput
from core.terms.matching import Rule
from core.terms.prompt_policy import (
    GLOSSARY_HEADER,
    GLOSSARY_MODE_PRE_PROMPT_POST,
    GLOSSARY_MODE_REPLACE_ONLY,
)
from subforge_app.filename_translator import translate_filename
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.progress_events import (
    PHASE_CANCELLED,
    PHASE_PLANNED,
    PHASE_RETRYING,
    PHASE_RUNNING,
    TERMINAL_PHASES,
    TranslationProgress,
)
from subforge_app.progress_manager import ProgressManager, build_progress_contract
from subforge_app.proper_noun_manager import ProperNounManager
from subforge_app.srt_parser import Subtitle, SrtParseError, parse, parse_with_diagnostics
from subforge_app.translator import BATCH_MODE_FIXED, BatchConfig, TranslateConfig, Translator
from tests.support import TEST_QSETTINGS_ORG, test_qsettings as QSettings, discard_unsaved_glossary_fixture


_MINIMAL_SRT = (
    "1\n"
    "00:00:00,000 --> 00:00:02,000\n"
    "Hello\n\n"
    "2\n"
    "00:00:02,000 --> 00:00:04,000\n"
    "World\n\n"
)


def _subtitles(count: int, prefix: str = "source") -> list[Subtitle]:
    return [
        Subtitle(
            id=index,
            start="00:00:00,000",
            end="00:00:01,000",
            text=f"{prefix} {index}",
        )
        for index in range(1, count + 1)
    ]


def _translator_without_client() -> Translator:
    translator = Translator.__new__(Translator)
    translator._stop_flag = False
    translator._log = lambda _message: None
    translator._prefer_backup = False
    # ``__new__`` 绕过了 ``__init__``：结构化进度的回调契约要手动补齐，
    # 计数字段由 ``translate()`` 自己重置。
    translator.progress_callback = None
    return translator


def _bare_translate_config(**overrides) -> TranslateConfig:
    config = TranslateConfig(batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4))
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


@pytest.fixture
def isolated_window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", tmp_path / "ui_settings.json")
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "MainWindowTest")
    QSettings("SubForgeTest", "UserSettingsTest").clear()
    QSettings("SubForgeTest", "MainWindowTest").clear()
    window = main_window_module.MainWindow()
    qtbot.addWidget(window, before_close_func=discard_unsaved_glossary_fixture)
    yield window
    discard_unsaved_glossary_fixture(window)
    window.close()


# ---------------------------------------------------------------------------
# P0-1 / P0-2  检查结果归属（原上下文分析归属回归，迁移到本地字幕检查）
# ---------------------------------------------------------------------------
def _check_report(path: str) -> SubtitleCheckReport:
    return SubtitleCheckReport(
        document_key=path,
        document_digest="",
        spelling=(
            SpellingResult(key="ann", first_surface="Ann", count=1, cue_ids=(1,)),
        ),
    )


def _capture_check_dialogs(monkeypatch, opened: list):
    """结果窗口只记录自己被哪个文件的报告打开过，不做任何交互。"""

    class RecordingDialog:
        Accepted = 1

        def __init__(self, report, glossary, proper_noun_manager, parent=None, **kwargs):
            opened.append(report.document_key)

        def exec(self):
            return 1

    monkeypatch.setattr(main_window_module, "SubtitleCheckDialog", RecordingDialog)


def test_check_result_binds_to_the_requesting_file_not_the_active_one(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    path_a = tmp_path / "a.srt"
    path_b = tmp_path / "b.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    path_b.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path_a), str(path_b)])

    opened: list[str] = []
    _capture_check_dialogs(monkeypatch, opened)

    window.translation_controller._switch_to_batch_file(str(path_a))
    request = window._begin_check_request(str(path_a))

    # 检查还在跑，用户切到了另一个文件。
    window.translation_controller._switch_to_batch_file(str(path_b))

    window._on_check_done({
        "path": request["path"],
        "token": request["token"],
        "report": _check_report(request["path"]),
    })

    assert opened == [request["path"]], "结果必须回到发起请求的那个文件"


def test_stale_check_result_is_discarded(isolated_window, monkeypatch, tmp_path):
    window = isolated_window
    path_a = tmp_path / "a.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path_a)])
    window.translation_controller._switch_to_batch_file(str(path_a))

    opened: list[str] = []
    _capture_check_dialogs(monkeypatch, opened)

    stale = window._begin_check_request(str(path_a))
    window._begin_check_request(str(path_a))  # 第二次请求作废了第一次

    window._on_check_done({
        "path": stale["path"],
        "token": stale["token"],
        "report": _check_report(stale["path"]),
    })

    assert opened == [], "过期结果必须被丢弃"


def test_a_result_without_source_information_is_ignored(isolated_window, monkeypatch, tmp_path):
    window = isolated_window
    path_a = tmp_path / "a.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path_a)])
    window.translation_controller._switch_to_batch_file(str(path_a))

    opened: list[str] = []
    _capture_check_dialogs(monkeypatch, opened)

    window._on_check_done({"path": str(path_a)})

    assert opened == []


def test_a_check_scans_the_documents_own_in_memory_preview(isolated_window, tmp_path):
    """检查绑定当前内存预览：合并/删除和字段替换前处理都还没写回磁盘。"""
    window = isolated_window
    path_a = tmp_path / "a.srt"
    path_b = tmp_path / "b.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    path_b.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nOther file\n\n", encoding="utf-8"
    )
    window.translation_controller._add_batch_file_paths([str(path_a), str(path_b)])
    window.translation_controller._switch_to_batch_file(str(path_a))

    document = window.translation_controller._document_manager.get(str(Path(path_a).resolve()))
    document.apply_source_rules([Rule("Hello", "Hi")])

    snapshot = window._subtitle_snapshot_for(str(Path(path_a).resolve()))

    assert [cue.text for cue in snapshot.cues] == ["Hi", "World"]
    assert path_a.read_text(encoding="utf-8").count("Hello") == 1, "磁盘文件未被改动"


def test_the_check_worker_never_reparses_the_srt_from_disk(tmp_path):
    """worker 收的是冻结快照；扫描结果必须来自快照而不是磁盘内容。"""
    from gui.worker import SubtitleCheckWorker

    srt_path = tmp_path / "a.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    snapshot = SubtitleSnapshot(
        document_key=str(srt_path),
        cues=(
            SubtitleCue(id=1, text="the the cat"),
            SubtitleCue(id=2, text="the the cat"),
        ),
    )
    worker = SubtitleCheckWorker(
        snapshot=snapshot, token=7, word_lists=EMPTY_WORD_LISTS
    )
    results: list[dict] = []
    worker.finished_signal.connect(results.append)

    worker.run()

    assert results, "本地检查必须产出结果"
    report = results[0]["report"]
    assert results[0]["token"] == 7
    assert report.counts["duplicate_cues"] == 2
    assert report.counts["double_words"] == 2
    assert [cue.text for cue in snapshot.cues] != ["Hello", "World"]


# ---------------------------------------------------------------------------
# P0-3 / P0-4  进度契约与恢复
# ---------------------------------------------------------------------------
def test_progress_contract_invalidates_when_subtitles_change():
    config = _bare_translate_config()
    original = _subtitles(4)
    changed = _subtitles(4)
    changed[2] = Subtitle(id=3, start=changed[2].start, end=changed[2].end, text="edited")

    progress = ProgressManager()
    progress.ensure_contract(build_progress_contract(original, config))
    progress.save_batch(0, {1: "a", 2: "b", 3: "c", 4: "d"})
    assert progress.is_batch_completed(0, [1, 2, 3, 4])

    assert progress.ensure_contract(build_progress_contract(changed, config)) is False
    assert progress.is_batch_completed(0, [1, 2, 3, 4]) is False
    assert progress.get_all_translations() == {}


def test_progress_contract_invalidates_when_batch_or_prompt_settings_change():
    subtitles = _subtitles(4)
    base = _bare_translate_config()
    progress = ProgressManager()
    progress.ensure_contract(build_progress_contract(subtitles, base))
    progress.save_batch(0, {1: "a", 2: "b", 3: "c", 4: "d"})

    rebatched = _bare_translate_config()
    rebatched.batch = BatchConfig(mode=BATCH_MODE_FIXED, max_count=2)
    assert progress.ensure_contract(build_progress_contract(subtitles, rebatched)) is False

    progress = ProgressManager()
    progress.ensure_contract(build_progress_contract(subtitles, base))
    progress.save_batch(0, {1: "a"})
    relanged = _bare_translate_config(target_lang="Japanese")
    assert progress.ensure_contract(build_progress_contract(subtitles, relanged)) is False

    progress = ProgressManager()
    progress.ensure_contract(build_progress_contract(subtitles, base))
    progress.save_batch(0, {1: "a"})
    reprompted = _bare_translate_config(context_revision="disabled")
    assert progress.ensure_contract(build_progress_contract(subtitles, reprompted)) is False

    for name, value in (
        ("proper_noun_prompt_force_all", True),
        ("proper_noun_prompt_similarity", 0.75),
        ("proper_noun_prompt_min_matching_chars", 3),
    ):
        progress = ProgressManager()
        progress.ensure_contract(build_progress_contract(subtitles, base))
        progress.save_batch(0, {1: "a"})
        changed = _bare_translate_config()
        setattr(changed, name, value)
        assert progress.ensure_contract(build_progress_contract(subtitles, changed)) is False


def test_progress_never_skips_a_batch_whose_ids_are_not_stored():
    progress = ProgressManager()
    progress.ensure_contract("contract")
    progress.save_batch(0, {1: "a", 2: "b"})

    assert progress.is_batch_completed(0, [1, 2]) is True
    # Same bare index, different content: must not be treated as done.
    assert progress.is_batch_completed(0, [1, 2, 3]) is False


def test_resume_keeps_the_latest_context_revision():
    subtitles = _subtitles(8)
    config = _bare_translate_config()
    progress = ProgressManager()
    progress.ensure_contract(build_progress_contract(subtitles, config))

    # Run 1: batch 0 fails, batch 1 succeeds and revises ids 3 and 4.
    progress.save_batch(1, {
        3: "revised 3",
        4: "revised 4",
        5: "translated 5",
        6: "translated 6",
        7: "translated 7",
        8: "translated 8",
    })

    resumed = _translator_without_client()
    resumed._client = SimpleNamespace(check_connection=lambda: None)
    resumed._backup_client = None
    resumed.config = config
    resumed.glossary = None
    resumed.proper_noun_manager = None
    resumed.detect_texts = {}
    resumed.existing_translations = {}
    resumed.progress = progress
    resumed.batch_callback = None

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        return {
            "translations": {subtitle.id: f"fresh {subtitle.id}" for subtitle in batch},
        }

    resumed._translate_sub_batch = MethodType(fake_translate_sub_batch, resumed)

    result = resumed.translate(subtitles)

    assert result[3] == "revised 3"
    assert result[4] == "revised 4"
    assert result[1] == "fresh 1"
    assert result[5] == "translated 5"


# ---------------------------------------------------------------------------
# P0-5  不完整文件的状态
# ---------------------------------------------------------------------------
def test_incomplete_file_keeps_progress_and_reports_missing_ids(tmp_path):
    from gui.worker import BatchTranslateWorker

    srt_path = tmp_path / "partial.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    resolved = str(Path(srt_path).resolve())

    worker = BatchTranslateWorker(
        srt_paths=[str(srt_path)],
        api_config=APIConfig(),
        translate_config=TranslateConfig(),
    )
    done = []
    worker.file_done_signal.connect(
        lambda path, translations, error, result=None: done.append(
            (path, dict(translations), error, result)
        )
    )

    def patched_translate_one_file(self, task_input, *args, **kwargs):
        progress = kwargs["progress"]
        progress.save_batch(0, {1: "只有第一条"})
        srt_path_arg = task_input.path
        return {
            "path": srt_path_arg,
            "subtitles": parse(srt_path_arg),
            "translations": {1: "只有第一条"},
            "error": None,
            "stopped": False,
            "status": "incomplete",
            "missing_ids": [2],
            "progress": progress,
        }

    worker._translate_one_file = MethodType(patched_translate_one_file, worker)
    worker.run()

    assert resolved in worker.progress_cache, "未完成文件必须保留进度以便下一轮续译"
    assert worker.incomplete_paths == [resolved]
    assert done[0][3]["status"] == "incomplete"
    assert done[0][3]["missing_ids"] == [2]


def test_partial_translation_reports_incomplete_status(tmp_path):
    from gui.worker import TranslateWorker

    srt_path = tmp_path / "partial.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")

    task_input = TranslationInput.from_subtitles(str(srt_path), parse(str(srt_path)))
    worker = TranslateWorker(
        task_input=task_input,
        api_config=APIConfig(),
        translate_config=TranslateConfig(),
    )

    class PartialTranslator:
        def __init__(self, *args, **kwargs):
            self._stop_flag = False

        def translate(self, subtitles, selected_ids=None):
            return {1: "只有第一条"}

        def stop(self):
            self._stop_flag = True

    import gui.worker as worker_module

    original = worker_module.Translator
    worker_module.Translator = PartialTranslator
    try:
        result = worker._translate_one_file(
            task_input,
            APIConfig(),
            TranslateConfig(),
            None,
            None,
        )
    finally:
        worker_module.Translator = original

    assert result["status"] == "incomplete"
    assert result["missing_ids"] == [2]


def test_pending_files_use_untranslated_ids(isolated_window, tmp_path):
    window = isolated_window
    srt_path = tmp_path / "partial.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    resolved = str(Path(srt_path).resolve())

    document = window.translation_controller._document_manager.get(resolved)
    document.set_translation(1, "只有第一条", window.translation_controller._post_process_settings())

    assert document.translated_count() == 1
    assert resolved in window.translation_controller._pending_batch_paths()


# ---------------------------------------------------------------------------
# P0-6  SRT 严格解析
# ---------------------------------------------------------------------------
def test_malformed_srt_is_not_silently_dropped(tmp_path):
    srt_path = tmp_path / "broken.srt"
    srt_path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHello\n\n"
        "two\n00:00:02,000 --> 00:00:04,000\nSecret line\n\n"
        "3\n00:00:04,000 -- 00:00:06,000\nAnother line\n\n"
        "4\n00:00:06,000 --> 00:00:08,000\nTail\n\n",
        encoding="utf-8",
    )

    with pytest.raises(SrtParseError) as excinfo:
        parse(str(srt_path))

    reasons = {diagnostic.reason for diagnostic in excinfo.value.diagnostics}
    assert "invalid_id" in reasons
    assert "invalid_timestamp" in reasons

    subtitles, diagnostics = parse_with_diagnostics(str(srt_path))
    assert [s.id for s in subtitles] == [1, 4]
    assert len(diagnostics) == 2
    # Diagnostics must stay free of subtitle bodies.
    joined = " ".join(d.detail for d in diagnostics)
    assert "Secret line" not in joined
    assert "Another line" not in joined


def test_whitespace_only_separator_line_still_splits_cues(tmp_path):
    """分隔空行含空格/制表符时，后一条 cue 不得被并进前一条的正文。

    编辑器与转码工具经常在空行上留下空白字符；被并掉的 cue 会连 ID 和时间轴一起
    从导出里消失，而且没有任何提示。
    """
    srt_path = tmp_path / "loose_separator.srt"
    srt_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n   \n"
        "2\n00:00:03,000 --> 00:00:04,000\nWorld\n\t\n"
        "3\n00:00:05,000 --> 00:00:06,000\nTail\n",
        encoding="utf-8",
    )

    subtitles = parse(str(srt_path))

    assert [s.id for s in subtitles] == [1, 2, 3]
    assert [s.text for s in subtitles] == ["Hello", "World", "Tail"]
    assert [s.start for s in subtitles] == [
        "00:00:01,000", "00:00:03,000", "00:00:05,000",
    ]


def test_cue_body_holding_another_cue_is_never_waved_through(tmp_path):
    """分隔空行整个缺失时必须留下 diagnostic，strict 模式不得放行。"""
    srt_path = tmp_path / "merged.srt"
    srt_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n"
        "2\n00:00:03,000 --> 00:00:04,000\nSwallowed line\n",
        encoding="utf-8",
    )

    with pytest.raises(SrtParseError) as excinfo:
        parse(str(srt_path))
    assert {d.reason for d in excinfo.value.diagnostics} == {"embedded_cue"}

    subtitles, diagnostics = parse_with_diagnostics(str(srt_path))
    assert [s.id for s in subtitles] == [1]
    assert len(diagnostics) == 1
    # Diagnostics must stay free of subtitle bodies.
    assert "Swallowed line" not in " ".join(d.detail for d in diagnostics)


def test_utf8_subtitles_are_never_decoded_as_a_single_byte_encoding(tmp_path, monkeypatch):
    """chardet 把短的 UTF-8 文件判成 windows-125x 时，整份字幕会静默变成乱码。

    单字节编码解码任何字节序列都不抛 `UnicodeDecodeError`，所以调用方那道
    `except UnicodeDecodeError` 兜底对这一最常见的误判形态完全无效。
    """
    import subforge_app.srt_parser as srt_parser

    srt_path = tmp_path / "chinese.srt"
    srt_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        srt_parser.chardet,
        "detect",
        lambda raw: {"encoding": "windows-1252", "confidence": 0.73},
    )

    subtitles = parse(str(srt_path))

    assert [s.text for s in subtitles] == ["你好世界"]
    assert srt_parser.detect_encoding(str(srt_path)) == "utf-8"


def test_a_confident_non_utf8_detection_is_still_honoured(tmp_path, monkeypatch):
    """正向对照：确实不是 UTF-8 且判定可信时，照常采用 chardet 的结果。"""
    import subforge_app.srt_parser as srt_parser

    srt_path = tmp_path / "gbk.srt"
    srt_path.write_bytes(
        "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n".encode("gbk")
    )
    monkeypatch.setattr(
        srt_parser.chardet,
        "detect",
        lambda raw: {"encoding": "gbk", "confidence": 0.99},
    )

    assert srt_parser.detect_encoding(str(srt_path)) == "gbk"
    assert [s.text for s in parse(str(srt_path))] == ["你好世界"]


def test_a_low_confidence_detection_falls_back_to_utf8(tmp_path, monkeypatch):
    import subforge_app.srt_parser as srt_parser

    srt_path = tmp_path / "unsure.srt"
    srt_path.write_bytes(
        "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n".encode("gbk")
    )
    monkeypatch.setattr(
        srt_parser.chardet,
        "detect",
        lambda raw: {"encoding": "iso-8859-7", "confidence": 0.31},
    )

    assert srt_parser.detect_encoding(str(srt_path)) == "utf-8"
    # 解不通的字节走 errors="replace"，但不会被当成"正常内容"整份乱码送去翻译。
    subtitles, _diagnostics = parse_with_diagnostics(str(srt_path))
    assert [s.id for s in subtitles] == [1]


def test_document_with_diagnostics_blocks_unconfirmed_auto_export(isolated_window, tmp_path):
    window = isolated_window
    srt_path = tmp_path / "broken.srt"
    srt_path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHello\n\n"
        "two\n00:00:02,000 --> 00:00:04,000\nDropped\n\n",
        encoding="utf-8",
    )
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    resolved = str(Path(srt_path).resolve())
    document = window.translation_controller._document_manager.get(resolved)

    assert document.diagnostics, "宽松解析必须带回 diagnostics"

    document.set_translation(1, "你好", window.translation_controller._post_process_settings())
    window.chk_auto_export.setChecked(True)
    logs = []
    window._log = logs.append
    window.translation_controller._submit_auto_export(resolved, document)

    assert resolved not in window.translation_controller._batch_auto_exported_paths


# ---------------------------------------------------------------------------
# P1  翻译入口不再执行连接预检
# ---------------------------------------------------------------------------
def test_translate_does_not_check_connection_before_batches():
    config = APIConfig(
        base_url="http://primary.invalid/v1",
        model="primary",
        backup_enabled=True,
        backup_base_url="http://backup.invalid/v1",
        backup_model="backup",
    )
    translator = Translator(
        api_config=config,
        translate_config=_bare_translate_config(),
    )
    used = []

    def unexpected_check():
        raise AssertionError("翻译前不应执行连接检查")

    translator._client.check_connection = unexpected_check
    translator._backup_client.check_connection = unexpected_check

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        used.append(self._prefer_backup)
        return {
            "translations": {subtitle.id: f"t{subtitle.id}" for subtitle in batch},
        }

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)

    result = translator.translate(_subtitles(2))

    assert result == {1: "t1", 2: "t2"}
    assert used == [False]


# ---------------------------------------------------------------------------
# P1  use_glossary 全链路
# ---------------------------------------------------------------------------
def test_use_glossary_roundtrips_through_qsettings_and_snapshot(isolated_window):
    window = isolated_window
    window.glossary.set_items([])
    window._sync_glossary_ui()
    window.glossary.set_items([
        Rule(source="Ann", target="安"),
    ])
    window._sync_glossary_ui()
    assert window.chk_use_glossary.isChecked() is True

    window.chk_use_glossary.setChecked(False)
    window._save_ui_settings()

    stored = window._settings_store.load()
    assert stored["use_glossary"] is False

    snapshot = json.loads(Path(window._settings_store._legacy_path).read_text(encoding="utf-8"))
    assert snapshot["use_glossary"] is False

    window.chk_use_glossary.setChecked(True)
    window._load_ui_settings()
    assert window.chk_use_glossary.isChecked() is False


def test_glossary_snapshot_is_frozen_for_the_run(tmp_path):
    from gui.worker import TranslateWorker

    glossary = GlossaryManager(default_path=str(tmp_path / "glossary.json"))
    glossary.set_items([Rule(source="Ann", target="安")])

    worker = TranslateWorker(
        task_input=TranslationInput(path="unused.srt"),
        api_config=APIConfig(base_url="http://x/v1", model="m"),
        translate_config=TranslateConfig(),
        glossary=glossary,
    )
    snapshot = worker._snapshot_glossary()
    glossary.set_items([Rule(source="Ann", target="安妮")])

    assert [rule.target for rule in snapshot.rules] == ["安"]


# ---------------------------------------------------------------------------
# P1  force_json 进入 RequestOptions
# ---------------------------------------------------------------------------
def test_force_json_reaches_request_options():
    translator = _translator_without_client()
    translator.config = _bare_translate_config(force_json=False, max_retries=1)
    translator._backup_client = None
    captured = []

    class FakeClient:
        def chat(self, system_prompt, user_prompt, options: RequestOptions):
            captured.append(options)
            return json.dumps({"tsl": [{"id": 1, "txt": "你好"}]})

    translator._client = FakeClient()

    result = translator._call_with_retry("system", "user", [1])

    assert result is not None
    assert captured[0].force_json is False


# ---------------------------------------------------------------------------
# P1  文件名翻译失败
# ---------------------------------------------------------------------------
def test_failed_filename_translation_does_not_produce_source_source(monkeypatch):
    def failing_chat(self, system_prompt, user_prompt, options):
        raise APIError("HTTP 500", fatal=True)

    monkeypatch.setattr("core.llm.client.LLMClient.chat", failing_chat)

    result = translate_filename(
        stem="episode01",
        source_lang="English",
        target_lang="Simplified Chinese",
        api_config=APIConfig(base_url="http://x/v1", model="m"),
    )

    assert result is None, "失败时必须显式返回 None，而不是原 stem"


def test_filename_worker_marks_failures_instead_of_echoing_the_stem(monkeypatch):
    from gui.worker import FilenameTranslateWorker

    calls = []

    def translate_filename(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr("gui.worker.translate_filename", translate_filename)
    worker = FilenameTranslateWorker(
        tasks=[{"path": "a.srt", "stem": "episode01", "cache_key": "k"}],
        api_config=APIConfig(base_url="http://x/v1", model="m"),
        source_lang="English",
        target_lang="Simplified Chinese",
        proper_noun_prompt_force_all=True,
        proper_noun_prompt_similarity=0.75,
        proper_noun_prompt_min_matching_chars=3,
    )
    results = {}
    worker.finished_signal.connect(results.update)
    worker.run()

    assert results["k"] is None
    assert calls[0]["proper_noun_prompt_force_all"] is True
    assert calls[0]["proper_noun_prompt_similarity"] == 0.75
    assert calls[0]["proper_noun_prompt_min_matching_chars"] == 3


@pytest.mark.parametrize(
    ("context_compact_prompt", "expected_compact_prompt"),
    [(False, False), (True, True), (None, True)],
)
def test_filename_recommendation_worker_uses_frozen_compact_prompt_context(
    monkeypatch, context_compact_prompt, expected_compact_prompt
):
    from core.bili_recommendations import VideoSubmissionRecommendation
    from gui.worker import FilenameTranslateWorker

    recommendation = VideoSubmissionRecommendation(
        "Translated title", 1, (2,), ("tag",)
    )
    captured = []

    def recommend_video_submission(_config, **kwargs):
        captured.append(kwargs)
        return recommendation

    monkeypatch.setattr(
        "gui.worker.recommend_video_submission", recommend_video_submission
    )
    context = {"description": "Description", "categories": (), "groups": ()}
    if context_compact_prompt is not None:
        context["compact_prompt"] = context_compact_prompt
    worker = FilenameTranslateWorker(
        tasks=[
            {
                "path": "video_title",
                "stem": "Title",
                "cache_key": "key",
                "title_mode": True,
            }
        ],
        api_config=APIConfig(base_url="https://api.test/v1", model="test"),
        video_recommendation_context=context,
    )
    context["compact_prompt"] = not expected_compact_prompt
    results = {}
    worker.finished_signal.connect(results.update)

    worker.run()

    assert captured[0]["compact_prompt"] is expected_compact_prompt
    assert isinstance(results["key"], VideoSubmissionRecommendation)
    assert results["key"] is recommendation


def test_main_window_falls_back_immediately_without_submission_title(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    srt_path = tmp_path / "episode01.srt"
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker,
        "start",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("filename lookup must not start a worker")
        ),
    )
    monkeypatch.setattr(
        "gui.worker.translate_filename",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("filename lookup must not translate")
        ),
    )
    window.chk_translate_filename.setChecked(True)
    collected = {}

    window.translation_controller._request_translated_stems([str(srt_path)], collected.update)

    assert collected == {str(srt_path): "译文_episode01"}
    assert not hasattr(window, "_filename_worker")
    assert not hasattr(window, "_filename_translation_requests")


# ---------------------------------------------------------------------------
# P1  术语表非法条目
# ---------------------------------------------------------------------------
def test_invalid_term_entry_is_not_overwritten_by_dialog_confirmation(tmp_path, monkeypatch):
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps({
            "format": "subforge.terms",
            "schema_version": 1,
            "glossary": [],
            "proper_nouns": [
                {"source": "Ann", "target": "安"},
                {"target": "缺少 source"},
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr("core.terms.storage._DEFAULT_TERMS_PATH", terms_path)

    manager = ProperNounManager()
    # 合法条目必须保留，不能因为一条非法记录整段清空。
    assert [entry.source for entry in manager.entries] == ["Ann"]

    # 用户打开对话框并点「确定」：set_items + auto_save 不得覆盖原始数据。
    manager.set_items(manager.entries)
    manager.auto_save()

    stored = json.loads(terms_path.read_text(encoding="utf-8"))
    assert len(stored["proper_nouns"]) == 2


# ---------------------------------------------------------------------------
# P2  日志隐私
# ---------------------------------------------------------------------------
def test_info_logs_never_contain_private_bodies(caplog, tmp_path, monkeypatch):
    secret_source = "SOURCE-SECRET-BODY"
    secret_translation = "TRANSLATION-SECRET-BODY"
    secret_term = "TERM-SECRET-BODY"
    secret_baseline = "BASELINE-SECRET-BODY"

    glossary = GlossaryManager(default_path=str(tmp_path / "g.json"))
    glossary.set_items([Rule(source=secret_term, target="X")])

    subtitles = [
        Subtitle(id=1, start="00:00:00,000", end="00:00:01,000", text=secret_source),
    ]

    response = json.dumps({"tsl": [{"id": 1, "txt": secret_translation}]}, ensure_ascii=False)

    class FakeClient:
        def check_connection(self):
            return None

        def chat(self, system_prompt, user_prompt, options):
            return response

        def cancel(self):
            pass

    translator = Translator(
        api_config=APIConfig(base_url="http://x/v1", model="m"),
        translate_config=_bare_translate_config(
            glossary_mode=GLOSSARY_MODE_PRE_PROMPT_POST
        ),
        glossary=glossary,
        detect_texts={1: secret_baseline},
    )
    translator._client = FakeClient()
    translator._backup_client = None

    with caplog.at_level(logging.INFO):
        translator.translate(subtitles)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    # 正向对照：整条链路确实跑完并写了 INFO 日志，而且经过私密正文的那几个
    # 环节只记了长度/条数。没有这一段，翻译器一行日志都不写时下面的
    # 「秘密不在日志里」恒真——脱敏与否根本没被测到。
    assert caplog.records, "没有捕获到任何 INFO 日志，下面的负向断言会恒真"
    assert "[translator:split_batches] 输入: 1 条字幕" in logged
    assert f"[translator:_post_process] sub_id=1 | 原始译文长度: {len(secret_translation)}" in logged
    assert "[translator:translate] 翻译完成 | 总译文: 1 条" in logged
    # 术语确实进了这一批（否则 secret_term 压根没经过日志侧）。
    assert "[terms:prompt_policy] 准入统计" in logged
    assert "'glossary_post_replace': 1" in logged

    for secret in (secret_source, secret_translation, secret_term, secret_baseline):
        assert secret not in logged, f"INFO 日志泄露了私密正文: {secret}"


# ---------------------------------------------------------------------------
# 本地检查取代了 LLM 上下文分析
# ---------------------------------------------------------------------------
def test_the_llm_context_analysis_chain_is_gone():
    """整条链路已删除：模块、sidecar 契约与提示词段落都不得留下残骸。"""
    for module in ("context_analyzer", "core.context_analysis", "gui.context_dialog"):
        with pytest.raises(ModuleNotFoundError):
            __import__(module)

    from subforge_app import translator as translator_module

    assert "{CONTEXT_SECTION}" not in translator_module.SYSTEM_PROMPT_BASE
    assert not hasattr(TranslateConfig(), "use_context_analysis")


def test_context_sidecars_are_never_created(isolated_window, tmp_path):
    window = isolated_window
    srt_path = tmp_path / "a.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    window.translation_controller._switch_to_batch_file(str(srt_path))

    assert list(tmp_path.glob("*.context.json")) == []


def test_similarity_detection_scans_every_subtitle_that_will_be_translated():
    glossary = GlossaryManager(default_path=None)
    glossary.set_items([Rule(source="Wembu", target="温布")])

    translator = _translator_without_client()
    translator.glossary = glossary
    translator.proper_noun_manager = None
    translator.detect_texts = {}
    translator.config = _bare_translate_config(
        glossary_mode=GLOSSARY_MODE_PRE_PROMPT_POST,
        context_revision="force_all",
    )
    translator.config.batch.context_size = 2
    translator.existing_translations = {}
    translator.progress = None
    translator.batch_callback = None

    subtitles = [
        Subtitle(id=1, start="00:00:00,000", end="00:00:01,000", text="Wembu arrives"),
        Subtitle(id=2, start="00:00:01,000", end="00:00:02,000", text="plain"),
        Subtitle(id=3, start="00:00:02,000", end="00:00:03,000", text="plain"),
    ]
    captured = {}

    def fake_call_with_retry(self, system_prompt, user_prompt, expected_ids, *args, **kwargs):
        captured["system"] = system_prompt
        captured["user"] = user_prompt
        return {"translations": [{"id": i, "translated_text": "x"} for i in expected_ids]}

    translator._call_with_retry = MethodType(fake_call_with_retry, translator)
    translator._post_process = MethodType(lambda self, sub_id, text: text, translator)

    translator._translate_sub_batch(subtitles, [subtitles[2]], {}, 0, 1)

    assert "Wembu" not in captured["system"]
    assert f'- "Wembu" -> "{glossary.rules[0].target}"' in captured["user"], (
        "相似度检测必须扫描上下文修订中真正会被翻译的字幕"
    )


def test_filename_glossary_modes_match_subtitle_semantics(monkeypatch):
    glossary = GlossaryManager(default_path=None)
    glossary.set_items([Rule(source="Ann", target="安")])

    seen = {}

    def fake_chat(self, system_prompt, user_prompt, options):
        seen["system"] = system_prompt
        return "Ann 的一天"

    monkeypatch.setattr("core.llm.client.LLMClient.chat", fake_chat)

    result = translate_filename(
        stem="Ann day",
        source_lang="English",
        target_lang="Simplified Chinese",
        api_config=APIConfig(base_url="http://x/v1", model="m"),
        glossary=glossary,
        glossary_mode=GLOSSARY_MODE_REPLACE_ONLY,
    )

    assert GLOSSARY_HEADER not in seen["system"], "replace_only 不应把词表写进提示词"
    assert result == "安 的一天", "replace_only 必须做译后替换"


# ---------------------------------------------------------------------------
# P0-7  结构化进度事件
# ---------------------------------------------------------------------------
def _progress_translator(config, progress=None):
    """一个只跑批次调度的 Translator，进度事件收集到返回的列表里。"""
    events: list[TranslationProgress] = []
    translator = _translator_without_client()
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator._backup_client = None
    translator.config = config
    translator.glossary = None
    translator.proper_noun_manager = None
    translator.detect_texts = {}
    translator.existing_translations = {}
    translator.progress = progress
    translator.batch_callback = None
    translator.progress_callback = events.append
    return translator, events


def test_failed_batch_keeps_its_real_index_in_progress_events():
    """第 1 批失败不再让第 2 批以「已完成 1 批」的身份出现。

    旧实现从日志里数 ``completed``/``skipped``，失败批次不计数，于是第 2 批
    上报的序号是 1——显示值和真实批次序号从此永久错位。
    """
    subtitles = _subtitles(8)
    config = _bare_translate_config()
    translator, events = _progress_translator(config)

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        if batch[0].id <= 4:
            return None
        return {
            "translations": {subtitle.id: f"翻译 {subtitle.id}" for subtitle in batch},
        }

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator.translate(subtitles)

    running = [event for event in events if event.phase == PHASE_RUNNING]
    # 每批两条：开始一条、落定一条。失败的第 1 批照样占用序号 1。
    assert [event.batch_index for event in running] == [1, 1, 2, 2]
    # 递归拆分只改 phase，绝不把总批次数撑大。
    assert {event.total_batches for event in events} == {2}
    assert any(event.phase == PHASE_RETRYING for event in events)

    final = running[-1]
    assert final.batch_index == 2
    assert final.target_count == 8
    assert final.succeeded_count == 4
    assert final.failed_count == 4
    assert final.settled_count == 8


def test_resume_and_retry_never_double_count_settled_subtitles():
    """存档恢复 + 重试不得把同一条字幕算两次。

    跳过的批次在 ``planned`` 时就从进度存储一次性计入；之后无论重放、重试还是
    递归拆分再次报告同一批 ID，落定数都必须保持是 8 而不是 12。
    """
    subtitles = _subtitles(8)
    config = _bare_translate_config()
    progress = ProgressManager()
    progress.ensure_contract(build_progress_contract(subtitles, config))
    progress.save_batch(1, {index: f"存档 {index}" for index in range(5, 9)})

    translator, events = _progress_translator(config, progress=progress)

    attempts = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        attempts.append(batch_idx)
        # 第一次整批失败，逼出递归拆分；拆开之后每一片都成功。
        if len(batch) > 2:
            return None
        return {
            "translations": {subtitle.id: f"翻译 {subtitle.id}" for subtitle in batch},
        }

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator.translate(subtitles)

    planned = next(event for event in events if event.phase == PHASE_PLANNED)
    assert planned.succeeded_count == 4  # 存档里的第 2 批
    assert planned.settled_count == 4

    final = events[-1]
    assert final.target_count == 8
    assert final.succeeded_count == 8
    assert final.failed_count == 0
    assert final.settled_count == 8
    assert all(event.settled_count <= 8 for event in events)


def test_worker_is_the_only_cancelled_terminal_producer(monkeypatch):
    """Translator 保留真实快照，worker 基于它生产恰好一个取消终态。"""
    from gui.worker import TranslateWorker
    import gui.worker as worker_module

    subtitles = _subtitles(10)
    config = _bare_translate_config()
    config.batch = BatchConfig(mode=BATCH_MODE_FIXED, max_count=2)
    translator_events: list[TranslationProgress] = []

    class CancelDuringBatchTranslator(Translator):
        def __init__(self, *args, **kwargs):
            original_callback = kwargs["progress_callback"]

            def observe(event):
                translator_events.append(event)
                original_callback(event)

            kwargs["progress_callback"] = observe
            super().__init__(*args, **kwargs)

        def _translate_sub_batch(
            self, all_subtitles, batch, current_translations, batch_idx, total_batches
        ):
            if batch_idx >= 2:
                self._stop_flag = True
                return None
            return {
                "translations": {
                    subtitle.id: f"翻译 {subtitle.id}" for subtitle in batch
                },
            }

    monkeypatch.setattr(worker_module, "Translator", CancelDuringBatchTranslator)
    task_input = TranslationInput.from_subtitles("cancel.srt", subtitles)
    worker = TranslateWorker(
        task_input=task_input,
        api_config=APIConfig(),
        translate_config=config,
    )
    worker_events: list[TranslationProgress] = []
    worker.progress_signal.connect(worker_events.append)

    result = worker._translate_one_file(
        task_input,
        APIConfig(),
        config,
        None,
        None,
    )

    assert not [event for event in translator_events if event.phase in TERMINAL_PHASES]
    terminal_events = [event for event in worker_events if event.phase in TERMINAL_PHASES]
    assert len(terminal_events) == 1, "worker 必须生产恰好一个终态事件"
    cancelled = terminal_events[0]
    assert cancelled.phase == PHASE_CANCELLED
    assert cancelled.target_count == 10
    assert cancelled.settled_count == 4
    assert cancelled.succeeded_count == 4
    assert cancelled.failed_count == 0
    assert result["status"] == "stopped"
    assert set(result["translations"]) == {1, 2, 3, 4}


@pytest.mark.parametrize("legacy_translator", [False, True])
def test_worker_keeps_cancelled_terminal_fallbacks(monkeypatch, legacy_translator):
    """Batch planning cancellation and legacy progress both have one terminal event."""
    from gui.worker import TranslateWorker
    import gui.worker as worker_module

    class PlanningStoppedTranslator(Translator):
        def _run_batches(self, *args, **kwargs):
            raise TranslationStoppedError("translation stopped")

    class LegacyStoppedTranslator:
        def __init__(self, *args, **kwargs):
            self._stop_flag = True

        def translate(self, subtitles, selected_ids=None):
            raise TranslationStoppedError("translation stopped")

        def stop(self):
            self._stop_flag = True

    translator_class = (
        LegacyStoppedTranslator if legacy_translator else PlanningStoppedTranslator
    )
    monkeypatch.setattr(worker_module, "Translator", translator_class)
    subtitles = _subtitles(2)
    task_input = TranslationInput.from_subtitles("legacy-cancel.srt", subtitles)
    worker = TranslateWorker(
        task_input=task_input,
        api_config=APIConfig(),
        translate_config=_bare_translate_config(),
    )
    events: list[TranslationProgress] = []
    worker.progress_signal.connect(events.append)

    result = worker._translate_one_file(
        task_input,
        APIConfig(),
        _bare_translate_config(),
        None,
        None,
    )

    terminal_events = [event for event in events if event.phase in TERMINAL_PHASES]
    assert len(terminal_events) == 1
    assert terminal_events[0].phase == PHASE_CANCELLED
    assert result["status"] == "stopped"


# ---------------------------------------------------------------------------
# 08  运行配置快照（点击开始那一刻冻结全部语义配置）
# ---------------------------------------------------------------------------
def _long_translation() -> str:
    """一条足够长的译文：不同断句设置下会排出不同的行数。"""
    return "这是一条足够长的译文用来验证断句设置是否被冻结"


def test_batch_config_edit_during_a_run_only_affects_the_next_run(isolated_window):
    window = isolated_window
    window.batch_mode_combo.setCurrentIndex(2)  # 固定条数
    window.batch_limit_spin.setValue(25)

    snapshot = window.translation_controller._capture_translation_snapshot()
    assert snapshot.translate_config.batch.max_count == 25

    # 第一批还阻塞在网络上时用户改了切分配置。
    window.batch_limit_spin.setValue(80)

    assert window.translation_controller._run_snapshot is snapshot
    assert snapshot.translate_config.batch.max_count == 25, "在跑的 run 不能换分批配置"

    next_snapshot = window.translation_controller._capture_translation_snapshot()
    assert next_snapshot.translate_config.batch.max_count == 80


def test_proper_noun_prompt_settings_are_frozen_per_run(isolated_window):
    window = isolated_window
    window.chk_proper_noun_force_all.setChecked(False)
    window.proper_noun_similarity_spin.setValue(50)
    window.proper_noun_min_chars_spin.setValue(5)

    snapshot = window.translation_controller._capture_translation_snapshot()
    window.chk_proper_noun_force_all.setChecked(True)
    window.proper_noun_similarity_spin.setValue(75)
    window.proper_noun_min_chars_spin.setValue(3)

    assert snapshot.translate_config.proper_noun_prompt_force_all is False
    assert snapshot.translate_config.proper_noun_prompt_similarity == 0.50
    assert snapshot.translate_config.proper_noun_prompt_min_matching_chars == 5
    next_snapshot = window.translation_controller._capture_translation_snapshot()
    assert next_snapshot.translate_config.proper_noun_prompt_force_all is True
    assert next_snapshot.translate_config.proper_noun_prompt_similarity == 0.75
    assert next_snapshot.translate_config.proper_noun_prompt_min_matching_chars == 3


def test_filename_worker_reads_proper_noun_parameters_from_its_snapshot(monkeypatch):
    from gui.worker import FilenameTranslateWorker
    from subforge_app.run_snapshot import TranslationRunSnapshot

    captured = []

    def translate_filename(**kwargs):
        captured.append(kwargs)
        return "translated"

    monkeypatch.setattr("gui.worker.translate_filename", translate_filename)
    snapshot = TranslationRunSnapshot.capture(
        api_config=APIConfig(base_url="http://x/v1", model="m"),
        translate_config=TranslateConfig(
            proper_noun_prompt_force_all=True,
            proper_noun_prompt_similarity=0.75,
            proper_noun_prompt_min_matching_chars=3,
        ),
    )
    worker = FilenameTranslateWorker(
        tasks=[{"path": "a.srt", "stem": "episode", "cache_key": "key"}],
        snapshot=snapshot,
    )
    worker.run()

    assert captured[0]["proper_noun_prompt_force_all"] is True
    assert captured[0]["proper_noun_prompt_similarity"] == 0.75
    assert captured[0]["proper_noun_prompt_min_matching_chars"] == 3


def test_snapshot_survives_api_term_and_concurrency_edits_mid_run(isolated_window, tmp_path):
    from gui.worker import BatchTranslateWorker

    window = isolated_window
    window.chk_use_glossary.setChecked(True)
    window.glossary.set_items([Rule(source="Ann", target="安")])
    window.api_config.model = "model-a"
    window.batch_thread_spin.setValue(3)

    # 批量入口在文件名前置翻译**之前**冻结配置。
    snapshot = window.translation_controller._capture_translation_snapshot()

    # 文件名翻译还在跑的时候，用户改了模型、术语和并发。
    window.api_config.model = "model-b"
    window.api_config.temperature = 0.9
    window.glossary.set_items([Rule(source="Ann", target="安妮")])
    window.batch_thread_spin.setValue(9)

    assert snapshot.api_config.model == "model-a"
    assert snapshot.api_config.temperature != 0.9
    assert [rule.target for rule in snapshot.glossary.rules] == ["安"]
    assert snapshot.max_workers == 3

    srt_path = tmp_path / "one.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    worker = BatchTranslateWorker(srt_paths=[str(srt_path)], snapshot=snapshot)
    assert worker.api_config.model == "model-a"
    assert worker.max_workers == 3
    assert worker.run_id == snapshot.run_id


def test_post_process_edits_are_deferred_to_one_atomic_reflow(isolated_window, tmp_path):
    window = isolated_window
    srt_path = tmp_path / "wrap.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    resolved = str(Path(srt_path).resolve())
    document = window.translation_controller._document_manager.get(resolved)

    window.target_chars_spin.setValue(8)
    window.hard_max_chars_spin.setValue(10)
    snapshot = window.translation_controller._capture_translation_snapshot()

    # 第一批落库，用的是冻结设置。
    window.translation_controller._on_batch((resolved, {1: _long_translation()}))
    during_run = document.translations[1]
    assert "\n" in during_run, "窄断句设置下这条译文应当被折行"

    # 运行途中用户放宽了断句设置。
    window.hard_max_chars_spin.setValue(60)
    window.target_chars_spin.setValue(40)
    assert window.translation_controller._post_process_changed_during_run is True
    assert window.translation_controller._run_post_process_settings() == snapshot.post_process

    # 后续批次仍然是同一套格式，绝不半途换排版。
    window.translation_controller._on_batch((resolved, {2: _long_translation()}))
    assert document.translations[2] == during_run

    # 任务结束后一次性重排整份译文。
    window.translation_controller._release_run_snapshot()
    assert window.translation_controller._run_snapshot is None
    assert "\n" not in document.translations[1]
    assert document.translations[1] == document.translations[2]


def test_run_snapshot_marks_the_configuration_behind_existing_translations(
    isolated_window, tmp_path
):
    window = isolated_window
    srt_path = tmp_path / "marked.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(srt_path)])
    resolved = str(Path(srt_path).resolve())
    document = window.translation_controller._document_manager.get(resolved)

    snapshot = window.translation_controller._capture_translation_snapshot()
    window.translation_controller._on_batch((resolved, {1: "你好"}))

    assert document.translation_fingerprint == snapshot.semantic_fingerprint
    assert document.translation_source_matches(snapshot.semantic_fingerprint)

    window.translation_controller._release_run_snapshot()
    window.api_config.model = "another-model"
    changed = window.translation_controller._capture_translation_snapshot()

    assert changed.semantic_fingerprint != snapshot.semantic_fingerprint
    assert not document.translation_source_matches(changed.semantic_fingerprint)


def test_dynamic_queue_requires_a_frozen_input_and_ignores_later_disk_edits(tmp_path):
    from gui.worker import BatchTranslateWorker
    from subforge_app.run_snapshot import TranslationRunSnapshot

    srt_path = tmp_path / "streamed.srt"
    srt_path.write_text(_MINIMAL_SRT, encoding="utf-8")
    other = tmp_path / "no_snapshot.srt"
    other.write_text(_MINIMAL_SRT, encoding="utf-8")

    worker = BatchTranslateWorker(
        srt_paths=[],
        snapshot=TranslationRunSnapshot.capture(api_config=APIConfig()),
        accept_dynamic_inputs=True,
    )
    # 模拟 run() 已经进入接受动态输入的状态。
    worker._is_running = True
    worker._accepting_live_inputs = True

    frozen = TranslationInput.from_subtitles(
        str(srt_path),
        [Subtitle(id=1, start="00:00:00,000", end="00:00:02,000", text="内存中的文本")],
    )
    assert worker.add_inputs([frozen]) == 1

    # 入队之后磁盘文件被改写：本次运行必须仍用内存快照。
    srt_path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n磁盘上的新文本\n\n", encoding="utf-8"
    )
    queued = worker._task_input_for(str(Path(srt_path).resolve()))
    assert [sub.text for sub in queued.subtitles] == ["内存中的文本"]

    # 没有注册快照的裸路径一律拒绝，而不是悄悄回读磁盘。
    assert worker.add_paths([str(other)]) == 0
    assert str(Path(other).resolve()) not in worker.srt_paths


def test_dynamic_batch_input_uses_the_active_snapshot_rules(isolated_window, tmp_path):
    window = isolated_window
    path = tmp_path / "dynamic.srt"
    path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nLegacy arrives\n\n",
        encoding="utf-8",
    )
    window.translation_controller._add_batch_file_paths([str(path)])
    window.glossary.set_items([Rule("Legacy", "Frozen")])
    window._sync_glossary_ui()
    window.chk_use_glossary.setChecked(True)
    snapshot = window.translation_controller._capture_translation_snapshot()

    window.glossary.set_items([Rule("Legacy", "Live")])
    task_input = window.translation_controller._batch_task_input_for(str(path), snapshot=snapshot)

    assert [subtitle.text for subtitle in task_input.subtitles] == ["Frozen arrives"]


def test_progress_contract_tracks_model_semantics_but_never_the_api_key():
    subtitles = _subtitles(2)
    config = _bare_translate_config()

    base = build_progress_contract(
        subtitles, config, api_config=APIConfig(model="m1", api_key="secret")
    )
    same_model_other_key = build_progress_contract(
        subtitles, config, api_config=APIConfig(model="m1", api_key="rotated")
    )
    other_model = build_progress_contract(
        subtitles, config, api_config=APIConfig(model="m2", api_key="secret")
    )
    other_temperature = build_progress_contract(
        subtitles,
        config,
        api_config=APIConfig(model="m1", api_key="secret", temperature=0.9),
    )
    other_endpoint = build_progress_contract(
        subtitles,
        config,
        api_config=APIConfig(model="m1", api_key="secret", base_url="http://elsewhere/v1"),
    )

    assert base == same_model_other_key, "换密钥不改变译文，不该让进度作废"
    assert base != other_model
    assert base != other_temperature
    assert base != other_endpoint


def test_incompatible_model_invalidates_stored_progress():
    subtitles = _subtitles(2)
    config = _bare_translate_config()
    progress = ProgressManager()
    progress.ensure_contract(
        build_progress_contract(subtitles, config, api_config=APIConfig(model="m1"))
    )
    progress.save_batch(0, {1: "旧模型的译文"})

    assert (
        progress.ensure_contract(
            build_progress_contract(subtitles, config, api_config=APIConfig(model="m2"))
        )
        is False
    )
    assert progress.get_all_translations() == {}


def test_run_snapshot_fingerprint_never_contains_secrets():
    from subforge_app.run_snapshot import TranslationRunSnapshot

    first = TranslationRunSnapshot.capture(
        api_config=APIConfig(model="m", api_key="key-one", backup_api_key="backup-one")
    )
    second = TranslationRunSnapshot.capture(
        api_config=APIConfig(model="m", api_key="key-two", backup_api_key="backup-two")
    )

    assert first.semantic_fingerprint == second.semantic_fingerprint
    serialized = json.dumps(first.semantic_payload(), ensure_ascii=False)
    assert "key-one" not in serialized
    assert "backup-one" not in serialized


def test_run_snapshot_does_not_alias_live_config_objects():
    from subforge_app.run_snapshot import TranslationRunSnapshot

    api_config = APIConfig(model="m")
    translate_config = TranslateConfig(batch=BatchConfig(max_count=10))
    glossary = GlossaryManager()
    glossary.set_items([Rule(source="Ann", target="安")])

    snapshot = TranslationRunSnapshot.capture(
        api_config=api_config,
        translate_config=translate_config,
        glossary=glossary,
    )

    api_config.model = "changed"
    translate_config.batch.max_count = 999
    translate_config.target_lang = "Japanese"
    glossary.set_items([Rule(source="Ann", target="安妮")])

    assert snapshot.api_config.model == "m"
    assert snapshot.translate_config.batch.max_count == 10
    assert snapshot.translate_config.target_lang != "Japanese"
    assert [rule.target for rule in snapshot.glossary.rules] == ["安"]


# ---------------------------------------------------------------------------
# 09  Translation task lifecycle and stale-event admission
# ---------------------------------------------------------------------------
def test_lifecycle_event_writes_to_its_frozen_document_after_switch(
    isolated_window, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    window = isolated_window
    path_a = tmp_path / "lifecycle-a.srt"
    path_b = tmp_path / "lifecycle-b.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    path_b.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path_a), str(path_b)])
    key_a = str(path_a.resolve())
    key_b = str(path_b.resolve())

    snapshot = window.translation_controller._build_run_snapshot()
    task = window.translation_controller._translation_tasks.try_start(
        "single",
        [key_a],
        {key_a: window.translation_controller._document_manager.revision(key_a)},
        snapshot=snapshot,
        run_id=snapshot.run_id,
    )
    assert task is not None
    window.translation_controller._translation_tasks.mark_running(task)
    window.translation_controller._run_snapshot = snapshot

    window.translation_controller._switch_to_batch_file(key_b)
    window.translation_controller._on_batch((key_a, {1: "belongs to A"}), task.run_id)

    assert window.translation_controller._document_manager.get(key_a).translations[1] == "belongs to A"
    assert window.translation_controller._document_manager.get(key_b).translations == {}
    assert window.translation_controller._document_manager.active_path == key_b

    window.translation_controller._translation_tasks.finish(task, TaskOutcome.SUCCEEDED)
    window.translation_controller._translation_tasks.cleanup(task)
    window.translation_controller._run_snapshot = None


def test_old_worker_events_cannot_clear_or_overwrite_the_new_worker(
    isolated_window, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    class FakeWorker:
        def __init__(self, running=True):
            self.running = running

        def isRunning(self):
            return self.running

    window = isolated_window
    path = tmp_path / "same.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    revision = window.translation_controller._document_manager.revision(key)

    first = window.translation_controller._translation_tasks.try_start(
        "single", [key], {key: revision}, run_id="old-run"
    )
    old_worker = FakeWorker(False)
    window.translation_controller._translation_tasks.attach_worker(first, old_worker)
    window.translation_controller._translation_tasks.finish(first, TaskOutcome.SUCCEEDED)
    assert window.translation_controller._translation_tasks.cleanup(first, old_worker) is True

    second = window.translation_controller._translation_tasks.try_start(
        "single", [key], {key: revision}, run_id="new-run"
    )
    new_worker = FakeWorker(True)
    window.translation_controller._translation_tasks.attach_worker(second, new_worker)
    window.translation_controller._translation_tasks.mark_running(second)
    window.translation_controller._worker = new_worker
    original_label = window.workspace_page.progress_label.text()

    window.translation_controller._on_error("late old error", old_worker, first.run_id, key)
    window.translation_controller._on_translation_worker_finished(old_worker)

    assert window.translation_controller._worker is new_worker
    assert window.workspace_page.progress_label.text() == original_label
    assert second.phase.value == "running"

    new_worker.running = False
    window.translation_controller._translation_tasks.finish(second, TaskOutcome.CANCELLED)
    assert window.translation_controller._translation_tasks.cleanup(second, new_worker) is True
    window.translation_controller._worker = None


def test_old_retranslate_worker_finish_cannot_clear_the_new_run_document(
    isolated_window, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    class FakeWorker:
        def __init__(self, running=True):
            self.running = running

        def isRunning(self):
            return self.running

    window = isolated_window
    path = tmp_path / "same-retranslate.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    document = window.translation_controller._document_manager.get(key)
    revision = window.translation_controller._document_manager.revision(key)

    first = window.translation_controller._translation_tasks.try_start(
        "retranslate", [key], {key: revision}, run_id="old-retranslate-run"
    )
    assert first is not None
    old_worker = FakeWorker(False)
    assert window.translation_controller._translation_tasks.attach_worker(first, old_worker)
    assert window.translation_controller._translation_tasks.finish(first, TaskOutcome.SUCCEEDED)
    assert window.translation_controller._translation_tasks.cleanup(first, old_worker) is True

    second = window.translation_controller._translation_tasks.try_start(
        "retranslate", [key], {key: revision}, run_id="new-retranslate-run"
    )
    assert second is not None
    new_worker = FakeWorker(True)
    assert window.translation_controller._translation_tasks.attach_worker(second, new_worker)
    assert window.translation_controller._translation_tasks.mark_running(second)
    window.translation_controller._retranslate_worker = new_worker
    window.translation_controller._retranslate_document = document

    window.translation_controller._on_retranslate_worker_finished(old_worker)

    assert window.translation_controller._retranslate_worker is new_worker
    assert window.translation_controller._retranslate_document is document
    assert second.phase is controller_module.TaskPhase.RUNNING

    window.translation_controller._on_retranslate_finished(
        {1: "new run result"}, new_worker, second.run_id, key
    )

    assert document.translations[1] == "new run result"
    new_worker.running = False
    window.translation_controller._on_retranslate_worker_finished(new_worker)


def test_delete_and_reimport_rejects_old_ui_event(isolated_window, tmp_path):
    from gui.translation_tasks import TaskOutcome

    window = isolated_window
    path = tmp_path / "reimport.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    old_revision = window.translation_controller._document_manager.revision(key)
    task = window.translation_controller._translation_tasks.try_start(
        "single", [key], {key: old_revision}, run_id="old-import"
    )
    assert task is not None

    window.translation_controller._document_manager.remove_paths({key})
    window.translation_controller._document_manager.import_paths([key])
    assert window.translation_controller._document_manager.revision(key) != old_revision

    window.translation_controller._on_batch((key, {1: "stale"}), task.run_id)
    assert window.translation_controller._document_manager.get(key).translations == {}

    window.translation_controller._translation_tasks.finish(task, TaskOutcome.CANCELLED)
    window.translation_controller._translation_tasks.cleanup(task)


def test_translate_worker_latches_stop_before_translator_creation(monkeypatch):
    from gui.worker import TranslateWorker

    constructed = []

    class MustNotConstruct:
        def __init__(self, *args, **kwargs):
            constructed.append(True)

    monkeypatch.setattr("gui.worker.Translator", MustNotConstruct)
    task_input = TranslationInput(
        path="early-stop.srt",
        subtitles=tuple(_subtitles(2)),
    )
    worker = TranslateWorker(
        task_input=task_input,
        api_config=APIConfig(),
        translate_config=TranslateConfig(),
    )
    completed = []
    worker.finished_signal.connect(
        lambda translations, stopped: completed.append((translations, stopped))
    )

    worker.request_stop()
    worker.request_stop()
    worker.run()

    assert constructed == []
    assert completed == [({}, True)]
    assert worker.result_status == "stopped"


def test_filename_request_cancels_for_terminal_active_translation(
    isolated_window, monkeypatch, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    window = isolated_window
    task = window.translation_controller._translation_tasks.try_start("batch", (), {})
    assert task is not None
    window.translation_controller._translation_tasks.finish(task, TaskOutcome.FAILED)
    started = []
    monkeypatch.setattr(
        main_window_module,
        "FilenameTranslateWorker",
        lambda **kwargs: started.append(kwargs),
    )
    continued = []
    cancelled = []

    window.translation_controller._request_translated_stems(
        [str(tmp_path / "terminal-name.srt")],
        continued.append,
        lambda: cancelled.append("cancelled"),
    )

    assert cancelled == ["cancelled"]
    assert continued == []
    assert started == []
    assert not hasattr(window, "_filename_worker")
    assert not hasattr(window, "_filename_translation_requests")
    assert window.translation_controller._translation_tasks.cleanup(task)


def test_translation_editor_cannot_commit_after_task_disables_editing(
    isolated_window, tmp_path
):
    from gui.subtitle_table import COL_TRANSLATION

    window = isolated_window
    path = tmp_path / "editor.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    window.translation_controller._switch_to_batch_file(str(path.resolve()))
    index = window.workspace_page.preview_model.index(0, COL_TRANSLATION)

    window.workspace_page.preview_model.set_editing_enabled(False)
    assert window.workspace_page.preview_model.setData(index, "late edit") is False
    assert window.translation_controller._document.translations == {}


def test_single_export_filename_wait_uses_the_requesting_document_snapshot(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    path_a = tmp_path / "export-a.srt"
    path_b = tmp_path / "export-b.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    path_b.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path_a), str(path_b)])
    key_a = str(path_a.resolve())
    key_b = str(path_b.resolve())
    settings = window.translation_controller._post_process_settings()
    for sub_id in (1, 2):
        window.translation_controller._document_manager.get(key_a).set_translation(
            sub_id, f"A translation {sub_id}", settings
        )
        window.translation_controller._document_manager.get(key_b).set_translation(
            sub_id, f"B translation {sub_id}", settings
        )
    window.translation_controller._switch_to_batch_file(key_a)

    continuations = []
    monkeypatch.setattr(window.translation_controller, "_request_translated_stems",
        lambda paths, callback, on_cancel=None: continuations.append(callback),
    )
    output = tmp_path / "exported.srt"
    monkeypatch.setattr(
        controller_module.FileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(output), "SRT 文件 (*.srt)"),
    )

    window.translation_controller._on_export_translated()
    window.translation_controller._switch_to_batch_file(key_b)
    continuations[0]({key_a: "translated-a"})

    content = output.read_text(encoding="utf-8")
    assert "A translation 1" in content
    assert "B translation 1" not in content


def _prepare_export_document(window, path: Path):
    key = str(path.resolve())
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([key])
    document = window.translation_controller._document_manager.get(key)
    assert document is not None
    document.translations = {1: "第一条译文", 2: "第二条译文"}
    return key, document


def _prepare_submission_title(window, subtitle_path: str, title: str):
    page = window.bili_upload_page
    window.target_lang_combo.setCurrentText("Simplified Chinese")
    video_path = str(Path(subtitle_path).with_suffix(".mp4"))
    record = page.session.create_manual(video_path)
    page.session.set_media_context(
        record.record_id, target_language="Simplified Chinese"
    )
    page.session.update_source_edits(record.record_id, translated_title=title)
    return record


def _forbid_export_filename_worker(*_args, **_kwargs):
    raise AssertionError("submission title lookup must not start filename translation")


def test_single_export_dialog_defaults_to_submission_title_not_template_title(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    srt_path = tmp_path / "episode.srt"
    key, _document = _prepare_export_document(window, srt_path)
    window.translation_controller._switch_to_batch_file(key)
    record = _prepare_submission_title(window, key, "片名译稿")
    window.bili_upload_page.session.edit_final_text(
        record.record_id, "title", "模板前缀"
    )
    window.chk_translate_filename.setChecked(True)
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker,
        "start",
        _forbid_export_filename_worker,
    )
    monkeypatch.setattr(
        "gui.worker.translate_filename", _forbid_export_filename_worker
    )
    defaults = []

    def choose_output(*args, **kwargs):
        defaults.append(args[2])
        return "", ""

    monkeypatch.setattr(controller_module.FileDialog, "getSaveFileName", choose_output)

    window.translation_controller._on_export_translated()

    assert len(defaults) == 1
    assert Path(defaults[0]).name == "片名译稿_episode.srt"
    assert "模板前缀" not in defaults[0]


def test_manual_batch_export_uses_each_submission_title_without_filename_worker(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    paths = [tmp_path / "first.srt", tmp_path / "second.srt"]
    keys = []
    for path, title in zip(paths, ("第一段", "第二段")):
        key, _document = _prepare_export_document(window, path)
        keys.append(key)
        _prepare_submission_title(window, key, title)
    window.chk_translate_filename.setChecked(True)
    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker,
        "start",
        _forbid_export_filename_worker,
    )
    monkeypatch.setattr(
        "gui.worker.translate_filename", _forbid_export_filename_worker
    )
    output_dir = tmp_path / "exported"
    output_dir.mkdir()
    monkeypatch.setattr(
        controller_module.FileDialog,
        "getExistingDirectory",
        lambda *args, **kwargs: str(output_dir),
    )
    submitted = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export",
        lambda tasks, automatic: submitted.append((tasks, automatic)),
    )

    window.translation_controller._on_batch_export()

    assert len(submitted) == 1
    tasks, automatic = submitted[0]
    assert automatic is False
    assert {task["path"]: task["stem"] for task in tasks} == {
        keys[0]: "第一段_first",
        keys[1]: "第二段_second",
    }


def test_auto_export_rereads_latest_title_using_frozen_filename_settings(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    key, document = _prepare_export_document(window, tmp_path / "clip.srt")
    record = _prepare_submission_title(window, key, "旧标题")
    window.chk_auto_export.setChecked(True)
    window.chk_translate_filename.setChecked(True)
    window.target_lang_combo.setCurrentText("Simplified Chinese")
    window.translation_controller._prepare_batch_auto_export_tracking({key: "旧_clip"})
    window.translation_controller._capture_translation_snapshot()
    window.bili_upload_page.session.update_source_edits(
        record.record_id, translated_title="新标题"
    )
    window.chk_translate_filename.setChecked(False)
    window.target_lang_combo.setCurrentText("English")
    submitted = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda tasks, automatic: submitted.extend(tasks)
    )

    window.translation_controller._submit_auto_export(key, document)

    assert [task["stem"] for task in submitted] == ["新标题_clip"]


def test_auto_export_disabled_snapshot_still_uses_fallback_after_checkbox_is_enabled(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    key, document = _prepare_export_document(window, tmp_path / "clip.srt")
    _prepare_submission_title(window, key, "片名")
    window.chk_auto_export.setChecked(True)
    window.chk_translate_filename.setChecked(False)
    window.target_lang_combo.setCurrentText("Simplified Chinese")
    window.translation_controller._prepare_batch_auto_export_tracking({key: "片名_clip"})
    window.translation_controller._capture_translation_snapshot()
    window.chk_translate_filename.setChecked(True)
    window.target_lang_combo.setCurrentText("English")
    submitted = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda tasks, automatic: submitted.extend(tasks)
    )

    window.translation_controller._submit_auto_export(key, document)

    assert [task["stem"] for task in submitted] == ["译文_clip"]


def test_whisper_subtitle_signal_links_external_output_without_adding_upload_track(
    isolated_window, tmp_path
):
    window = isolated_window
    page = window.bili_upload_page
    subtitle_path = str((tmp_path / "output" / "episode.srt").resolve())
    video_path = str((tmp_path / "media" / "episode.wav").resolve())
    record = page.session.create_manual(video_path)
    page.session.set_media_context(
        record.record_id, target_language="Simplified Chinese"
    )
    page.session.update_source_edits(record.record_id, translated_title="转录标题")
    window.whisper_transcribe_page.subtitle_source_discovered.emit(
        subtitle_path, video_path, ""
    )
    window.chk_translate_filename.setChecked(True)

    stems = window.translation_controller._translated_export_stems([subtitle_path])

    assert stems == {subtitle_path: "转录标题_episode"}
    assert record.upload_selection.subtitles == ()


class _FakeBatchWorker:
    """Batch worker stand-in: records stop requests and never touches the network."""

    def __init__(self, srt_paths=()):
        self.srt_paths = list(srt_paths)
        self.running = True
        self.stop_requests = 0

    def isRunning(self):
        return self.running

    def request_stop(self):
        self.stop_requests += 1
        self.running = False


def _silence_info_bars(monkeypatch) -> list:
    """Record InfoBar popups instead of building real widgets."""

    alerts: list = []

    def _record(kind):
        def _call(*args, **kwargs):
            alerts.append((kind, kwargs.get("title")))
            return None

        return _call

    monkeypatch.setattr(
        main_window_module,
        "InfoBar",
        SimpleNamespace(
            error=_record("error"),
            warning=_record("warning"),
            info=_record("info"),
            success=_record("success"),
        ),
    )
    return alerts


def _running_batch_task(window, keys):
    """Own the global mutation slot with a running, fake-backed batch task."""

    task, snapshot = window.translation_controller._begin_translation_task("batch", list(keys))
    assert task is not None and snapshot is not None
    window.translation_controller._run_snapshot = snapshot
    worker = _FakeBatchWorker(keys)
    worker.snapshot = snapshot
    worker.task_inputs = window.translation_controller._task_inputs_for(list(keys), snapshot=snapshot)
    assert window.translation_controller._translation_tasks.attach_worker(task, worker)
    window.translation_controller._batch_worker = worker
    assert window.translation_controller._translation_tasks.mark_running(task)
    return task, snapshot, worker


def _drop_task(window, task):
    window.translation_controller._batch_worker = None
    window.translation_controller._translation_tasks.cancel_closing()
    if not task.cleaned:
        worker = task.worker
        assert worker is not None
        window.translation_controller._translation_tasks.finish(task, task.cancel_outcome)
        assert window.translation_controller._translation_tasks.cleanup(task, worker) is True
    window.translation_controller._run_snapshot = None


def test_user_stop_terminal_callback_records_cancelled_outcome(
    isolated_window, monkeypatch, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    window = isolated_window
    path = tmp_path / "user-stopped.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    task, _snapshot, worker = _running_batch_task(window, [key])
    _silence_info_bars(monkeypatch)

    window.translation_controller._on_stop()
    window.translation_controller._on_batch_all_done(worker, {}, True)

    assert task.kind == "batch"
    assert task.outcome is TaskOutcome.CANCELLED
    assert task.phase is controller_module.TaskPhase.CANCELLED

    _drop_task(window, task)


def test_single_file_error_callback_records_failed_outcome(
    isolated_window, monkeypatch, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    window = isolated_window
    path = tmp_path / "single-failed.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    task, snapshot = window.translation_controller._begin_translation_task("single", [key])
    assert task is not None and snapshot is not None
    worker = _FakeBatchWorker([key])
    assert window.translation_controller._translation_tasks.attach_worker(task, worker)
    assert window.translation_controller._translation_tasks.mark_running(task)
    window.translation_controller._worker = worker
    _silence_info_bars(monkeypatch)

    window.translation_controller._on_error("single failure", worker, task.run_id, key)

    assert task.kind == "single"
    assert task.outcome is TaskOutcome.FAILED
    assert task.phase is controller_module.TaskPhase.FAILED

    worker.running = False
    window.translation_controller._on_translation_worker_finished(worker)


def test_batch_failure_terminal_callback_records_failed_outcome(
    isolated_window, monkeypatch, tmp_path
):
    from gui.translation_tasks import TaskOutcome

    window = isolated_window
    path = tmp_path / "batch-failed.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    task, _snapshot, worker = _running_batch_task(window, [key])
    _silence_info_bars(monkeypatch)
    results = {
        key: {
            "translations": {},
            "error": "batch failure",
            "status": controller_module.STATUS_ERROR,
            "missing_ids": [1, 2],
        }
    }

    window.translation_controller._on_batch_all_done(worker, results, False)

    assert task.kind == "batch"
    assert task.outcome is TaskOutcome.FAILED
    assert task.phase is controller_module.TaskPhase.FAILED

    worker.running = False
    window.translation_controller._on_batch_worker_finished(worker)


def test_filename_request_cancels_during_stopped_batch_task(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    path = tmp_path / "queued-name.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    task, _snapshot, batch_worker = _running_batch_task(window, [key])
    window.translation_controller._on_stop()

    started = []
    monkeypatch.setattr(
        main_window_module,
        "FilenameTranslateWorker",
        lambda **kwargs: started.append(kwargs),
    )
    continued = []
    cancelled = []
    window.translation_controller._request_translated_stems(
        [key], continued.append, lambda: cancelled.append("cancelled")
    )

    assert task.phase is controller_module.TaskPhase.STOP_REQUESTED
    assert batch_worker.stop_requests == 1
    assert cancelled == ["cancelled"]
    assert continued == []
    assert started == []
    assert not hasattr(window, "_filename_worker")
    assert not hasattr(window, "_filename_translation_requests")
    _drop_task(window, task)


def test_filename_requests_cancel_once_when_closing(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    keys = [str(tmp_path / f"closing-{index}.srt") for index in range(3)]
    started = []
    monkeypatch.setattr(
        main_window_module,
        "FilenameTranslateWorker",
        lambda **kwargs: started.append(kwargs),
    )
    window.translation_controller._translation_tasks.begin_closing()
    continued = []
    cancelled = []

    for key in keys:
        window.translation_controller._request_translated_stems(
            [key], continued.append, lambda key=key: cancelled.append(key)
        )

    assert window.translation_controller._translation_tasks.closing is True
    assert sorted(cancelled) == sorted(keys)
    assert continued == []
    assert started == []
    assert not hasattr(window, "_filename_worker")
    assert not hasattr(window, "_filename_translation_requests")
    window.translation_controller._translation_tasks.cancel_closing()


def test_return_to_program_still_records_the_batch_translation_as_closed(
    isolated_window, monkeypatch, tmp_path
):
    """关闭触发的停止即使用户「返回程序」，终态也必须是 CLOSED 而不是 CANCELLED。"""

    from gui.translation_tasks import TaskOutcome

    from PyQt5.QtGui import QCloseEvent

    window = isolated_window
    path_a = tmp_path / "closed-a.srt"
    path_b = tmp_path / "closed-b.srt"
    path_a.write_text(_MINIMAL_SRT, encoding="utf-8")
    path_b.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path_a), str(path_b)])
    keys = [str(path_a.resolve()), str(path_b.resolve())]

    task, _snapshot, batch_worker = _running_batch_task(window, keys)
    alerts = _silence_info_bars(monkeypatch)

    event = QCloseEvent()
    window.closeEvent(event)

    assert event.isAccepted() is False
    assert batch_worker.stop_requests == 1
    assert task.close_requested is True
    assert task.phase is controller_module.TaskPhase.STOP_REQUESTED

    # 用户点「返回程序」：closing 解除，但取消的起因仍然是关闭。
    window._cancel_translation_closing()
    assert window.translation_controller._translation_tasks.closing is False
    assert task.close_requested is True

    alerts.clear()
    window.translation_controller._on_batch_all_done(batch_worker, {}, True)

    assert task.outcome is TaskOutcome.CLOSED
    assert task.cancelled is True
    assert task.phase is controller_module.TaskPhase.CANCELLED
    assert window.translation_controller._batch_cancelled is True
    assert window.translation_controller._batch_translation_finished is False
    assert window.workspace_page.progress_label.text().startswith("批量翻译已停止")
    # 停止不是失败：不能弹出任何错误/警告提示。
    assert alerts == []

    _drop_task(window, task)


_BATCH_RUN_CONTROLS = (
    "btn_batch_output_browse",
    "chk_auto_export",
    "chk_pack_export",
    "batch_thread_spin",
    "action_export_original",
    "action_export_translated",
)


#: 导出动作由翻译页自持，其余是设置页挂在主窗口上的控件。
_PAGE_BATCH_CONTROLS = {"action_export_original", "action_export_translated"}


def _batch_control(window, name: str):
    owner = window.workspace_page if name in _PAGE_BATCH_CONTROLS else window
    return getattr(owner, name)


def _batch_control_states(window) -> dict:
    return {name: _batch_control(window, name).isEnabled() for name in _BATCH_RUN_CONTROLS}


#: 批量结束后的应有状态：配置类控件全部恢复；导出按钮跟随当前文档
#: （已加载但尚无译文 -> 只能导出原文）。
_BATCH_CONTROLS_IDLE = {
    "btn_batch_output_browse": True,
    "chk_auto_export": True,
    "chk_pack_export": True,
    "batch_thread_spin": True,
    "action_export_original": True,
    "action_export_translated": False,
}


def _configure_api(window) -> None:
    window.api_config.base_url = "https://api.test/v1"
    window.api_config.model = "test-model"


def test_close_driven_stop_then_return_restores_the_batch_controls(
    isolated_window, monkeypatch, tmp_path
):
    """关闭驱动的停止落地后再「返回程序」，批量控件不得被永久禁用。"""

    from PyQt5.QtGui import QCloseEvent

    window = isolated_window
    path = tmp_path / "closed-controls.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    window.translation_controller._switch_to_batch_file(key)
    task, _snapshot, worker = _running_batch_task(window, [key])
    _silence_info_bars(monkeypatch)

    # start_batch 的禁用段（这些控件在运行期一律锁死）。
    for name in _BATCH_RUN_CONTROLS:
        _batch_control(window, name).setEnabled(False)

    event = QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted() is False
    # 停止落地时 closing 仍为 True：_on_batch_all_done 会早退。
    window.translation_controller._on_batch_all_done(worker, {}, True)
    worker.running = False
    window.translation_controller._on_batch_worker_finished(worker)

    # 用户点「返回程序」。
    window._cancel_translation_closing()

    assert window.workspace_page.btn_translate.isEnabled() is True
    assert _batch_control_states(window) == _BATCH_CONTROLS_IDLE


def test_batch_controls_stay_disabled_while_the_batch_is_running(
    isolated_window, monkeypatch, tmp_path
):
    """正向对照：运行中重绘能力表不得把运行期锁死的控件放开。"""

    window = isolated_window
    path = tmp_path / "running-controls.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    task, _snapshot, worker = _running_batch_task(window, [key])
    _silence_info_bars(monkeypatch)

    window.translation_controller._render_translation_capabilities()

    assert _batch_control_states(window) == {
        name: False for name in _BATCH_RUN_CONTROLS
    }
    assert window.workspace_page.btn_translate.isEnabled() is False

    worker.running = False
    _drop_task(window, task)


def test_running_batch_allows_selected_pending_file_to_use_an_open_slot(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    path = tmp_path / "selected-pending.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    window.translation_controller._switch_to_batch_file(key)
    window.glossary.set_items([Rule("Hello", "Frozen")])
    window._sync_glossary_ui()
    window.chk_use_glossary.setChecked(True)
    task, _snapshot, worker = _running_batch_task(window, [key])
    window.glossary.set_items([Rule("Hello", "Live")])
    queued = []
    worker.can_prioritize_input = lambda selected: selected == key
    worker.prioritize_input = lambda task_input: queued.append(task_input) or True
    _configure_api(window)
    _silence_info_bars(monkeypatch)

    window.translation_controller._render_translation_capabilities()

    assert window.workspace_page.btn_start.isEnabled() is False
    assert window.workspace_page.action_prioritize_current.isEnabled() is True
    window.translation_controller._on_prioritize_current_file()
    assert [task_input.path for task_input in queued] == [key]
    assert [subtitle.text for subtitle in queued[0].subtitles] == ["Frozen", "World"]
    assert window.translation_controller._translation_tasks.active_task() is task
    assert worker.stop_requests == 0

    worker.running = False
    _drop_task(window, task)


def test_second_translate_all_keeps_the_current_run_and_scope(
    isolated_window, monkeypatch, tmp_path
):
    window = isolated_window
    path = tmp_path / "restart-all.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    task, _snapshot, worker = _running_batch_task(window, [key])
    _configure_api(window)
    _silence_info_bars(monkeypatch)

    window.translation_controller._on_batch_translate_all()

    assert worker.stop_requests == 0
    assert window.translation_controller._translation_tasks.active_task() is task
    restarted = []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: restarted.append((args, kwargs)),
    )
    window.translation_controller._on_batch_all_done(worker, {}, True)
    worker.running = False
    window.translation_controller._on_batch_worker_finished(worker)

    assert task.cleaned is True
    assert restarted == []


def test_a_failing_batch_result_handler_still_leaves_the_ui_idle(
    isolated_window, monkeypatch, tmp_path
):
    """`_on_batch_all_done` 内部抛异常时界面不得停在运行态。"""

    window = isolated_window
    path = tmp_path / "handler-boom.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    key = str(path.resolve())
    window.translation_controller._switch_to_batch_file(key)
    task, _snapshot, worker = _running_batch_task(window, [key])
    _silence_info_bars(monkeypatch)
    for name in _BATCH_RUN_CONTROLS:
        _batch_control(window, name).setEnabled(False)
    window.workspace_page.btn_stop.setEnabled(True)

    original_update = window.translation_controller._update_batch_list
    calls: list = []

    def _boom_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("批量列表刷新炸了")
        return original_update()

    monkeypatch.setattr(window.translation_controller, "_update_batch_list", _boom_once)

    window.translation_controller._on_batch_all_done(worker, {}, False)
    worker.running = False
    window.translation_controller._on_batch_worker_finished(worker)

    assert window.workspace_page.btn_stop.isEnabled() is False
    assert window.workspace_page.btn_translate.isEnabled() is True
    assert _batch_control_states(window) == _BATCH_CONTROLS_IDLE


def test_a_failure_between_attach_and_start_releases_the_task_registry(
    isolated_window, monkeypatch, tmp_path
):
    """附着之后、`worker.start()` 之前抛异常不得让注册表被永久占位。"""

    window = isolated_window
    path = tmp_path / "attach-boom.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    _configure_api(window)
    _silence_info_bars(monkeypatch)

    class _ExplodingWorker(_FakeBatchWorker):
        run_id = "attach-boom-run"

        def __init__(self, **kwargs):
            super().__init__(kwargs.get("srt_paths", ()))
            self.running = False
            self.log_signal = SimpleNamespace(connect=lambda *_: None)
            self.progress_signal = SimpleNamespace(connect=lambda *_: None)
            self.batch_signal = SimpleNamespace(connect=lambda *_: None)
            self.loaded_signal = SimpleNamespace(connect=lambda *_: None)
            self.file_start_signal = SimpleNamespace(connect=lambda *_: None)
            self.file_done_signal = SimpleNamespace(connect=lambda *_: None)
            self.finished_signal = SimpleNamespace(connect=lambda *_: None)
            self.error_signal = SimpleNamespace(connect=lambda *_: None)
            self.started = SimpleNamespace(connect=lambda *_: None)
            # 12 次 connect 里的任意一次失败都等价：这里模拟最后一次。
            self.finished = SimpleNamespace(
                connect=lambda *_: (_ for _ in ()).throw(
                    RuntimeError("connect 失败")
                )
            )

        def start(self):  # pragma: no cover - 永远走不到
            raise AssertionError("start() 不应被调用")

    monkeypatch.setattr(controller_module, "BatchTranslateWorker", _ExplodingWorker)

    window.chk_auto_export.setChecked(False)
    window.translation_controller._on_batch_translate_all()

    capabilities = window.translation_controller._translation_tasks.capabilities()
    assert capabilities.can_start_translation is True
    assert capabilities.can_close is True
    assert window.translation_controller._translation_tasks.tasks() == ()
    assert window.translation_controller._batch_worker is None


def test_batch_resume_prompt_never_takes_task_ownership(
    isolated_window, monkeypatch, tmp_path
):
    """「配置已变化」待决期间不得占住任务所有权。

    原先的顺序是「先 `_begin_translation_task` 注册任务并冻结快照，再弹模态问」。
    弹框期间任务已经归属本次运行：用户若在此时强杀进程（那个弹窗恰好又是点不动
    的，见 `gui/fluent_dialogs.py`），注册表里就留下一个有 task、无 worker 的僵尸
    项，`finished` 永远不来、`cleanup` 永远跑不了，此后既不能再翻译也关不掉窗口。
    现在这道门跑在任何状态变更之前，问题待决时注册表必须是干净的。
    """

    window = isolated_window
    path = tmp_path / "resume-prompt.srt"
    path.write_text(_MINIMAL_SRT, encoding="utf-8")
    window.translation_controller._add_batch_file_paths([str(path)])
    _configure_api(window)
    _silence_info_bars(monkeypatch)

    # 一半已译、且那半来自另一套配置——这正是「续译会混用配置」的那种情况。
    # 必须留下未译的一条，否则这批压根不需要续译，走不到这道门。
    document = window.translation_controller._document_manager.get(str(path))
    document.translations = {1: "你好"}
    document.record_translation_source("another-run-fingerprint")

    prompts: list = []
    monkeypatch.setattr(window.translation_controller, "_resume_config_change_gate",
        lambda incompatible, **kwargs: (prompts.append(list(incompatible)), False)[1],
    )
    window.chk_auto_export.setChecked(False)

    window.translation_controller._on_batch_translate_all()

    assert prompts == [[path.name]], "待续译文件的配置不兼容，必须问一次"
    capabilities = window.translation_controller._translation_tasks.capabilities()
    assert capabilities.can_start_translation is True
    assert capabilities.can_close is True
    assert window.translation_controller._translation_tasks.tasks() == ()
    assert window.translation_controller._run_snapshot is None
    assert window.translation_controller._batch_worker is None


# ---------------------------------------------------------------------------
# 视频标题翻译 worker 的生命周期（批次 5 / D-1）
# ---------------------------------------------------------------------------
def _prepare_video_title_translation(window, monkeypatch, recommend_stub):
    """给统一投稿页装好 API、一个来源记录和组合翻译/推荐替身。"""

    from media_source.embedded_metadata import VideoMetadata

    page = window.bili_upload_page
    # These tests launch title workers explicitly to inspect their physical lifetime.
    page.missing_titles_detected.disconnect()
    window.api_config.base_url = "https://api.test/v1"
    window.api_config.model = "test-model"
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video-a",
            title="Ultimate Hell Match",
            description="",
            source_url="https://example.test/video-a",
            uploader="Ozryl",
            handle="Ozryl",
            media_path="",
            origin="online",
        )
    )
    record = page.session.find_by_url("https://example.test/video-a")
    assert record is not None
    monkeypatch.setattr("gui.worker.recommend_video_submission", recommend_stub)
    return record


def _recommendation(title: str, *, tid=None, group_ids=(), tags=()):
    from core.bili_recommendations import VideoSubmissionRecommendation

    return VideoSubmissionRecommendation(title, tid, tuple(group_ids), tuple(tags))


def _request_current_video_title(window, title: str) -> None:
    page = window.bili_upload_page
    if page.source_form.title_edit.text() != title:
        page.source_form.title_edit.setText(title)
    page.source_form.translate_button.click()


def _only_title_worker(window):
    """标题翻译现在允许并发，单条请求时集合里必须正好一个 worker。"""

    workers = tuple(window._video_title_workers)
    assert len(workers) == 1
    return workers[0]


def test_video_title_translation_preserves_punctuation_and_full_length(monkeypatch):
    prompts = []
    translated = '比赛: "终局" / 谁赢了? ' + "完整标题" * 30

    class Client:
        def __init__(self, config):
            pass

        def chat(self, system_prompt, user_prompt, options):
            prompts.append((system_prompt, user_prompt))
            return translated

    monkeypatch.setattr("subforge_app.filename_translator.LLMClient", Client)
    args = dict(stem="The final match?", source_lang="English", target_lang="Chinese",
                api_config=APIConfig(base_url="https://api.test/v1", model="test"))
    assert translate_filename(**args, title_mode=True) == translated
    assert "视频标题翻译助手" in prompts[0][0]
    assert "原标题:" in prompts[0][1]
    filename = translate_filename(**args)
    assert len(filename) <= 100
    assert not any(char in filename for char in ':"/?')


@pytest.mark.serial
def test_unified_page_uses_one_call_and_keeps_recommendations_as_candidates(
    isolated_window, qtbot, monkeypatch
):
    from media_source.embedded_metadata import VideoMetadata

    window = isolated_window
    page = window.bili_upload_page
    page.missing_titles_detected.disconnect()
    window.api_config.base_url = "https://api.test/v1"
    window.api_config.model = "test-model"
    window.chk_bili_auto_category_recommendation.setChecked(True)
    window.chk_bili_auto_tag_recommendation.setChecked(True)
    page.apply_video_form_settings(
        {
            "title_template": "【熟】${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": [
                '{"name":"默认组","tags":["基础标签","${TRtitle}"],"default":true}'
            ],
        }
    )
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video",
            title="Original title",
            description="Description",
            source_url="https://example.test/video",
            uploader="Uploader",
            handle="handle",
            media_path="",
            origin="online",
        )
    )
    initial_tid = page.archive_form.archive_meta().tid
    candidate_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != initial_tid
    )

    calls = []

    class Client:
        def __init__(self, _config):
            pass

        def chat(self, system, user, options):
            calls.append((system, user, options))
            return json.dumps(
                {
                    "translated_title": "Translated title",
                    "tid": candidate_tid,
                    "group_ids": [0],
                    "tags": ["单标签"],
                },
                ensure_ascii=False,
            )

        def close(self):
            return None

    monkeypatch.setattr("core.bili_recommendations.LLMClient", Client)
    record_a = page.session.current
    assert record_a is not None
    page._start_title_request(record_a.record_id, automatic=True)
    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=5000)

    assert len(calls) == 1
    assert calls[0][2].max_total_attempts == 1
    assert '"tag_groups"' in calls[0][1]
    assert "${TRtitle}" in calls[0][1]

    assert record_a.source.translated_title == "Translated title"
    assert page.source_form.translated_title_edit.text() == "Translated title"
    form = page.archive_form
    final = form.archive_meta()
    assert final.title == "【熟】Translated title"
    assert final.desc == "Description"
    assert final.tags == ()
    assert final.tid == initial_tid

    candidates = form.candidate_snapshot()
    assert candidates.category_tid == candidate_tid
    assert candidates.category_state == "success"
    assert candidates.tag_state == "success"
    assert tuple(group.tags for group in candidates.tag_groups) == (
        ("基础标签", "Translated title"),
    )
    assert candidates.tags == ("单标签",)

    window.chk_bili_compact_recommendation_prompt.setChecked(False)
    qtbot.wait(20)
    assert form.candidate_snapshot() == candidates
    assert not window._video_title_workers
    assert len(calls) == 1

    form.category_recommendation_apply_button.click()
    form.tag_recommendation_apply_button.click()
    applied = form.archive_meta()
    assert applied.tags == ("基础标签", "Translated title", "单标签")
    assert applied.tid == candidate_tid

    page.record_metadata(
        VideoMetadata(
            key="https://example.test/second",
            title="Second title",
            source_url="https://example.test/second",
            uploader="Second uploader",
            media_path="",
            origin="online",
        )
    )
    record_b = page.session.find_by_url("https://example.test/second")
    assert record_b is not None
    assert page.session.current_record_id == record_a.record_id
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(record_b.record_id)
    )
    assert page.session.current_record_id == record_b.record_id
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(record_a.record_id)
    )
    assert form.archive_meta().title == "【熟】Translated title"
    assert form.archive_meta().tags == ("基础标签", "Translated title", "单标签")
    assert form.archive_meta().tid == candidate_tid
    assert form.candidate_snapshot().category_tid == candidate_tid
    page.on_api_config_changed(window.api_config)
    assert len(calls) == 1


@pytest.mark.serial
@pytest.mark.parametrize("mode", ["title_only", "recommend_only", "automatic_combined"])
@pytest.mark.parametrize("compact", [True, False])
def test_submission_modes_use_one_protocol_call_and_honor_prompt_setting(
    isolated_window, qtbot, monkeypatch, mode, compact
):
    from media_source.embedded_metadata import VideoMetadata
    import core.bili_recommendations as recommendation_module

    window = isolated_window
    page = window.bili_upload_page
    page.missing_titles_detected.disconnect()
    window.api_config.base_url = "https://api.test/v1"
    window.api_config.model = "test-model"
    window.chk_bili_compact_recommendation_prompt.setChecked(compact)
    page.set_recommendation_prompt_compact(compact)
    window.chk_bili_auto_category_recommendation.setChecked(True)
    window.chk_bili_auto_tag_recommendation.setChecked(True)
    page.apply_video_form_settings(
        {
            "title_template": "【熟】${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": [
                '{"name":"默认组","tags":["基础标签","${TRtitle}"],"default":true}'
            ],
        }
    )
    page.record_metadata(
        VideoMetadata(
            key=f"https://example.test/{mode}-{compact}",
            title="Original title",
            description="Description",
            source_url=f"https://example.test/{mode}-{compact}",
            uploader="Uploader",
            handle="handle",
            media_path="",
            origin="online",
        )
    )
    record = page.session.current
    assert record is not None
    initial_tid = page.archive_form.archive_meta().tid
    candidate_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != initial_tid
    )
    captured_requests: list[dict[str, object]] = []
    api_calls: list[tuple[str, str, object]] = []
    if mode == "title_only":
        answer = {"translated_title": "Title only result"}
        page.archive_form.set_recommendation_candidates(
            tags=("Existing tag candidate",), tid=candidate_tid
        )
        page._recommendations.adopt_completed_results(category=True, tags=True)
        prior_candidates = page.archive_form.candidate_snapshot()
    elif mode == "recommend_only":
        answer = {"tid": candidate_tid, "group_ids": [0], "tags": ["Recommended tag"]}
        page.set_translated_title(record.record_id, "Keep this title")
        prior_title = record.source.translated_title
        prior_final_title = page.archive_form.archive_meta().title
    else:
        answer = {
            "translated_title": "Combined result",
            "tid": candidate_tid,
            "group_ids": [0],
            "tags": ["Combined tag"],
        }

    class Client:
        def __init__(self, _config):
            pass

        def chat(self, system, user, options):
            api_calls.append((system, user, options))
            return json.dumps(answer, ensure_ascii=False)

        def close(self):
            return None

    original_recommend = recommendation_module.recommend_video_submission

    def track_request(config, **kwargs):
        captured_requests.append(dict(kwargs))
        return original_recommend(config, **kwargs)

    monkeypatch.setattr("core.bili_recommendations.LLMClient", Client)
    monkeypatch.setattr("gui.worker.recommend_video_submission", track_request)
    monkeypatch.setattr(
        "gui.bili_recommendation_controller.recommend_video_submission",
        track_request,
    )

    if mode == "title_only":
        page.source_form.translate_button.click()
        window.chk_bili_compact_recommendation_prompt.setChecked(not compact)
        qtbot.waitUntil(lambda: not window._video_title_workers, timeout=5000)
    elif mode == "recommend_only":
        page.archive_form.category_recommendation_button.click()
        window.chk_bili_compact_recommendation_prompt.setChecked(not compact)
        qtbot.waitUntil(lambda: not page._function_workers, timeout=5000)
    else:
        page._start_title_request(record.record_id, automatic=True)
        window.chk_bili_compact_recommendation_prompt.setChecked(not compact)
        qtbot.waitUntil(lambda: not window._video_title_workers, timeout=5000)

    assert len(captured_requests) == 1
    assert len(api_calls) == 1
    request = captured_requests[0]
    assert request["compact_prompt"] is compact
    assert api_calls[0][2].max_total_attempts == 1
    model_input = json.loads(api_calls[0][1].split("数据：", 1)[1])
    user_prompt = api_calls[0][1]
    if mode == "title_only":
        assert request["include_title"] is True
        assert request["include_category"] is False
        assert request["include_tags"] is False
        assert request["source_lang"] == window.source_lang_combo.currentText()
        assert request["target_lang"] == window.target_lang_combo.currentText()
        assert set(model_input) == {"title", "source_lang", "target_lang"}
        assert record.source.translated_title == "Title only result"
        assert page.archive_form.candidate_snapshot() == prior_candidates
        assert page.archive_form.archive_meta().tid == initial_tid
        assert "translated_title" in user_prompt
        assert "tid" not in user_prompt
    elif mode == "recommend_only":
        assert request["include_title"] is False
        assert request["include_category"] is True
        assert request["include_tags"] is True
        assert request["source_lang"] == request["target_lang"] == ""
        assert set(model_input) == {
            "title",
            "description",
            "include_category",
            "include_tags",
            "categories",
            "tag_groups",
        }
        assert record.source.translated_title == prior_title
        assert page.archive_form.archive_meta().title == prior_final_title
        assert page.archive_form.candidate_snapshot().category_tid == candidate_tid
        assert page.archive_form.candidate_snapshot().tags == ("Recommended tag",)
        assert all(field in user_prompt for field in ("tid", "group_ids", "tags"))
        assert "translated_title" not in user_prompt
    else:
        assert request["include_title"] is True
        assert request["include_category"] is True
        assert request["include_tags"] is True
        assert set(model_input) == {
            "title",
            "description",
            "include_category",
            "include_tags",
            "categories",
            "tag_groups",
            "source_lang",
            "target_lang",
        }
        assert record.source.translated_title == "Combined result"
        assert page.archive_form.candidate_snapshot().category_tid == candidate_tid
        assert page.archive_form.candidate_snapshot().tags == ("Combined tag",)
        assert all(field in user_prompt for field in ("translated_title", "tid", "group_ids"))


def test_discovered_titles_auto_translate_independently_of_subtitle_tasks(
    isolated_window, monkeypatch
):
    from PyQt5.QtCore import QObject, pyqtSignal
    from media_source.embedded_metadata import VideoMetadata

    class TitleWorker(QObject):
        finished_signal = pyqtSignal(dict)
        error_signal = pyqtSignal(str)
        finished = pyqtSignal()

        def __init__(self, **kwargs):
            super().__init__()
            self.kwargs = kwargs
            self.task = kwargs["tasks"][0]

        def start(self):
            pass

        def isRunning(self):
            return False

    window = isolated_window
    monkeypatch.setattr(main_window_module, "FilenameTranslateWorker", TitleWorker)
    window.api_config.base_url = ""
    window.api_config.model = ""
    page = window.bili_upload_page
    page._launch_media_discovery = lambda *_args: None
    page.record_metadata(VideoMetadata(
        key="https://example.test/a", title="First", description="",
        source_url="https://example.test/a", uploader="",
        handle="", media_path="", origin="online",
    ))
    assert not window._video_title_workers
    window.api_config.base_url = "https://api.test/v1"
    window.api_config.model = "test-model"
    window.chk_translate_filename.setChecked(False)
    task = window.translation_controller._translation_tasks.try_start("single", ["srt"], {"srt": 0})
    window._on_api_config_changed()
    page.record_metadata(VideoMetadata(
        key="https://example.test/b", title="Second", description="",
        source_url="https://example.test/b", uploader="",
        handle="", media_path="", origin="online",
    ))
    record_a = page.session.find_by_url("https://example.test/a")
    record_b = page.session.find_by_url("https://example.test/b")
    assert record_a is not None and record_b is not None
    assert page.session.current_record_id == record_a.record_id
    assert page._automatic_submission_ready is True
    page._automatic_submission_timer.stop()
    page._start_automatic_submissions()
    assert len(window._video_title_workers) == 2
    assert window.translation_controller._translation_tasks.active_task() is task
    window._translate_missing_video_titles()
    page._automatic_submission_timer.stop()
    page._start_automatic_submissions()
    assert len(window._video_title_workers) == 2
    for worker in tuple(window._video_title_workers):
        assert worker.task["title_mode"] is True
        assert worker.kwargs["proper_noun_prompt_force_all"] is False
        assert worker.kwargs["proper_noun_prompt_similarity"] == 0.50
        assert worker.kwargs["proper_noun_prompt_min_matching_chars"] == 5
        worker.finished_signal.emit(
            {
                worker.task["cache_key"]: _recommendation(
                    "译:" + worker.task["stem"]
                )
            }
        )
        worker.finished.emit()
    assert record_a.source.translated_title == "译:First"
    assert record_b.source.translated_title == "译:Second"
    assert page.session.current_record_id == record_a.record_id
    assert page.source_form.translated_title_edit.text() == "译:First"
    assert not window._video_title_workers
    page._automatic_submission_timer.stop()
    page._start_automatic_submissions()
    assert not window._video_title_workers
    window.translation_controller._translation_tasks = controller_module.TranslationTaskRegistry()


@pytest.mark.serial
def test_video_title_worker_reference_survives_until_the_thread_finishes(
    isolated_window, qtbot, monkeypatch
):
    """业务信号是在 ``run()`` 内部发出的，此刻丢引用等于运行中析构 QThread。

    ``self._video_title_workers`` 持有该 QThread 在 Python 侧的唯一引用：把释放点放在
    ``finished_signal``/``error_signal`` 上，引用计数会在线程仍在运行时归零，Qt 直接
    qFatal「Destroyed while thread is still running」并终止进程，连 traceback 都没有；
    ``closeEvent`` 的 ``isRunning()`` 守卫同时被架空。释放点必须是物理 ``QThread.finished``。
    """

    window = isolated_window
    release = threading.Event()

    def recommend(_config, *, title, **_kwargs):
        release.wait(timeout=5)
        return _recommendation("地狱厨房")

    record = _prepare_video_title_translation(window, monkeypatch, recommend)

    _request_current_video_title(window, "Ultimate Hell Match")
    worker = _only_title_worker(window)
    page = window.bili_upload_page
    assert worker.isRunning()
    assert page.source_form.translate_button.isEnabled() is False

    # DirectConnection 在发信号的线程里同步执行，用来固定「业务信号确实是在
    # run() 内部、线程仍活着时发出的」这一前提。
    emitted_while_running: list[bool] = []
    worker.finished_signal.connect(
        lambda _results: emitted_while_running.append(worker.isRunning()),
        Qt.DirectConnection,
    )
    # 这条是队列连接，且连接在产品代码的 finish 之后，因此它看到的是
    # 「finish 槽刚跑完」的状态：窗口此时必须仍然持有 worker。
    observed: list[tuple[bool, bool]] = []
    worker.finished_signal.connect(
        lambda _results: observed.append(
            (
                worker in window._video_title_workers,
                page.source_form.translate_button.isEnabled(),
            )
        )
    )

    release.set()
    qtbot.waitUntil(lambda: bool(observed), timeout=3000)
    assert emitted_while_running == [True]
    assert observed == [(True, False)]

    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=3000)
    assert worker.isFinished() is True
    # 正向对照：界面结果照旧落地，按钮照旧恢复。
    assert page.source_form.translate_button.isEnabled() is True
    assert record.source.translated_title == "地狱厨房"


@pytest.mark.serial
def test_video_title_worker_failure_also_releases_only_on_thread_finish(
    isolated_window, qtbot, monkeypatch
):
    """失败路径同理：``error_signal`` 也是在 ``run()`` 内部发出的。"""

    window = isolated_window
    alerts = _silence_info_bars(monkeypatch)
    logs: list[str] = []
    monkeypatch.setattr(window, "_log", logs.append)

    release = threading.Event()

    def recommend(_config, *, title, **_kwargs):
        release.wait(timeout=5)
        raise RuntimeError("上游拒绝")

    record = _prepare_video_title_translation(window, monkeypatch, recommend)

    _request_current_video_title(window, "Ultimate Hell Match")
    worker = _only_title_worker(window)
    page = window.bili_upload_page
    assert worker.isRunning()

    emitted_while_running: list[bool] = []
    worker.error_signal.connect(
        lambda _error: emitted_while_running.append(worker.isRunning()),
        Qt.DirectConnection,
    )
    observed: list[tuple[bool, bool]] = []
    worker.error_signal.connect(
        lambda _error: observed.append(
            (
                worker in window._video_title_workers,
                page.source_form.translate_button.isEnabled(),
            )
        )
    )

    release.set()
    qtbot.waitUntil(lambda: bool(observed), timeout=3000)
    assert emitted_while_running == [True]
    assert observed == [(True, False)]

    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=3000)
    assert worker.isFinished() is True
    assert page.source_form.translate_button.isEnabled() is True
    assert record.source.translated_title == ""
    assert any("标题翻译失败" in message for message in logs)
    assert alerts == [("error", "标题翻译失败")]


@pytest.mark.serial
def test_video_title_translation_can_be_requested_again_after_the_thread_retires(
    isolated_window, qtbot, monkeypatch
):
    """把释放点推后到 ``finished`` 之后，第二次请求仍然必须能跑起来。"""

    window = isolated_window
    calls: list[str] = []

    def recommend(_config, *, title, **_kwargs):
        calls.append(title)
        return _recommendation(f"译名{len(calls)}")

    record = _prepare_video_title_translation(window, monkeypatch, recommend)

    _request_current_video_title(window, "第一次")
    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=3000)
    _request_current_video_title(window, "第二次")
    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=3000)

    assert calls == ["第一次", "第二次"]
    assert record.source.translated_title == "译名2"


@pytest.mark.serial
def test_two_videos_can_have_their_titles_translated_at_the_same_time(
    isolated_window, qtbot, monkeypatch
):
    """全局单 worker 槽位会把第二条请求静默丢掉，按钮同时对所有视频变灰。

    真实日志里主 API 超时 180s、备用 API 再连接失败 60s，一次点击就锁死界面 4
    分钟：`gui/main_window.py` 里的 `if self._video_title_worker is not None:
    return` 连提示都没有。每条视频各自一个 worker，互不阻塞。
    """

    from media_source.embedded_metadata import VideoMetadata

    window = isolated_window
    release = threading.Event()

    def recommend(_config, *, title, **_kwargs):
        release.wait(timeout=5)
        return _recommendation(f"译名:{title}")

    record_a = _prepare_video_title_translation(window, monkeypatch, recommend)
    page = window.bili_upload_page
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video-b",
            title="Second Video",
            description="",
            source_url="https://example.test/video-b",
            uploader="Ozryl",
            handle="Ozryl",
            media_path="",
            origin="online",
        )
    )
    record_b = page.session.find_by_url("https://example.test/video-b")
    assert record_b is not None

    _request_current_video_title(window, "第一条")
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(record_b.record_id)
    )
    _request_current_video_title(window, "第二条")

    assert len(window._video_title_workers) == 2
    assert all(worker.isRunning() for worker in window._video_title_workers)

    release.set()
    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=5000)

    assert record_a.source.translated_title == "译名:第一条"
    assert record_b.source.translated_title == "译名:第二条"
    assert page.session.current_record_id == record_b.record_id
    assert page.source_form.translated_title_edit.text() == "译名:第二条"
    assert page.source_form.translate_button.isEnabled() is True
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(record_a.record_id)
    )
    assert page.source_form.translated_title_edit.text() == "译名:第一条"


@pytest.mark.serial
def test_an_empty_combined_result_is_reported_without_blanking_the_source(
    isolated_window, qtbot, monkeypatch
):
    """组合请求没有译文时不能把空值写进来源资料。

    worker 仍可能因 API 失败而带着空结果发出完成信号；主窗口必须将其作为失败处理，
    保留原标题和当前最终稿件。
    """

    window = isolated_window
    alerts = _silence_info_bars(monkeypatch)
    logs: list[str] = []
    monkeypatch.setattr(window, "_log", logs.append)

    record = _prepare_video_title_translation(
        window, monkeypatch, lambda *a, **k: None
    )

    _request_current_video_title(window, "Ultimate Hell Match")
    qtbot.waitUntil(lambda: not window._video_title_workers, timeout=5000)

    page = window.bili_upload_page
    assert record.source.title == "Ultimate Hell Match"
    assert record.source.translated_title == ""
    assert page.source_form.translate_button.isEnabled() is True
    assert any("标题翻译失败" in message for message in logs)
    assert alerts == [("error", "标题翻译失败")]


@pytest.mark.serial
def test_video_title_worker_start_failure_releases_the_reference(
    isolated_window, monkeypatch
):
    """``start()`` 抛异常时 ``finished`` 永不发出，引用必须就地释放。"""

    window = isolated_window
    alerts = _silence_info_bars(monkeypatch)
    logs: list[str] = []
    monkeypatch.setattr(window, "_log", logs.append)

    def fail_start(_worker):
        raise RuntimeError("thread unavailable")

    monkeypatch.setattr(
        main_window_module.FilenameTranslateWorker, "start", fail_start
    )
    record = _prepare_video_title_translation(
        window, monkeypatch, lambda *a, **k: _recommendation("unused")
    )

    _request_current_video_title(window, "Ultimate Hell Match")

    assert not window._video_title_workers
    assert window.bili_upload_page.source_form.translate_button.isEnabled() is True
    assert any("标题翻译失败" in message for message in logs)
    assert alerts == [("error", "标题翻译失败")]


def test_common_timestamp_variants_are_accepted_and_normalized(tmp_path):
    """单位数小时、以 ``.`` 作小数分隔、超过 99 小时都是真实工具的产出。

    严格到只认两位小时 + 逗号 + 三位毫秒，会给每个这样的块记一条
    ``invalid_timestamp``，strict 模式随即拒收整份其实完全可读的文件。
    """
    srt_path = tmp_path / "variants.srt"
    srt_path.write_text(
        "1\n0:00:01,000 --> 0:00:02,000\nA\n\n"
        "2\n00:00:03.000 --> 00:00:04.500\nB\n\n"
        "3\n100:00:05,00 --> 100:00:06,5\nC\n\n",
        encoding="utf-8",
    )

    subtitles = parse(str(srt_path))

    assert [s.id for s in subtitles] == [1, 2, 3]
    assert [s.start for s in subtitles] == [
        "00:00:01,000", "00:00:03,000", "100:00:05,000",
    ]
    assert [s.end for s in subtitles] == [
        "00:00:02,000", "00:00:04,500", "100:00:06,500",
    ]


def test_a_genuinely_broken_timestamp_is_still_rejected(tmp_path):
    """正向对照：放宽接受面不等于什么都收。"""
    srt_path = tmp_path / "broken.srt"
    srt_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nA\n\n"
        "2\n00:00:03 --> 00:00:04\nB\n\n",
        encoding="utf-8",
    )

    with pytest.raises(SrtParseError) as excinfo:
        parse(str(srt_path))

    assert {d.reason for d in excinfo.value.diagnostics} == {"invalid_timestamp"}


@pytest.mark.serial
@pytest.mark.parametrize("missing_translation", [True, False])
@pytest.mark.parametrize("category,tags", [(False, False), (True, False), (False, True), (True, True)])
def test_automatic_submission_scheduler_runs_one_real_worker_and_core_call_per_record(
    isolated_window, qtbot, monkeypatch, missing_translation, category, tags
):
    import core.bili_recommendations as recommendation_module
    import gui.bili_recommendation_controller as controller_module
    import gui.worker as worker_module
    from media_source.embedded_metadata import VideoMetadata

    window = isolated_window
    page = window.bili_upload_page
    page.missing_titles_detected.disconnect()
    page._launch_media_discovery = lambda *_args: None
    window.api_config.base_url = "https://api.test/v1"
    window.api_config.model = "test-model"
    monkeypatch.setattr(window.api_config, "is_ready", lambda: True)
    page._api_config = window.api_config
    page.apply_video_form_settings(
        {
            "title_template": "${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": [
                '{"name":"Default","tags":["base-tag"],"default":true}'
            ],
        }
    )
    page.set_recommendation_automatic_options(category=category, tags=tags)
    for key, title in (("a", "Title A"), ("b", "Title B")):
        page.record_metadata(
            VideoMetadata(
                key=f"https://example.test/{key}",
                title=title,
                description=f"Description {key}",
                source_url=f"https://example.test/{key}",
                uploader=f"Uploader {key}",
                handle=f"Uploader {key}",
                media_path="",
                origin="online",
            )
        )
    records = {
        record.source.title: record for record in page.session.records
    }
    record_a = records["Title A"]
    record_b = records["Title B"]
    if not missing_translation:
        for record, translated in (
            (record_a, "Existing A"),
            (record_b, "Existing B"),
        ):
            page.session.update_source_edits(
                record.record_id, {"translated_title": translated}, manual=True
            )
            page._apply_derived_fields(
                record.record_id,
                update_form=record.record_id == page.session.current_record_id,
            )
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(record_a.record_id)
    )
    assert page.session.current_record_id == record_a.record_id
    assert page._api_config is window.api_config

    request_events: list[tuple[str, str, dict[str, object] | None]] = []
    page.translate_title_requested.connect(
        lambda key, title: request_events.append(
            (key, title, page.submission_recommendation_request(key))
        )
    )
    core_calls: list[dict[str, object]] = []
    controller_calls: list[dict[str, object]] = []
    api_calls: list[dict[str, object]] = []
    recommendation_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    )
    original_recommend = recommendation_module.recommend_video_submission

    def count_worker_core(config, **kwargs):
        core_calls.append(dict(kwargs))
        return original_recommend(config, **kwargs)

    def count_controller_core(config, **kwargs):
        controller_calls.append(dict(kwargs))
        return original_recommend(config, **kwargs)

    class Client:
        def __init__(self, _config):
            pass

        def chat(self, _system, user, _options):
            payload = json.loads(user.split("数据：", 1)[1])
            api_calls.append(payload)
            if "include_category" not in payload:
                result = {"translated_title": f"Localized {payload['title']}"}
            else:
                include_title = "source_lang" in payload
                include_category = bool(payload["include_category"])
                include_tags = bool(payload["include_tags"])
                result = {
                    "tid": recommendation_tid if include_category else None,
                    "group_ids": [0] if include_tags else [],
                    "tags": [f"Suggested {payload['title']}"] if include_tags else [],
                }
                if include_title:
                    result["translated_title"] = f"Localized {payload['title']}"
            return json.dumps(result, ensure_ascii=False)

        def close(self):
            return None

        def cancel(self):
            return None

    monkeypatch.setattr(recommendation_module, "LLMClient", Client)
    monkeypatch.setattr(worker_module, "recommend_video_submission", count_worker_core)
    monkeypatch.setattr(
        controller_module, "recommend_video_submission", count_controller_core
    )

    page.request_automatic_submissions(delay_ms=0)
    page._start_automatic_submissions()
    expected_worker_count = 0 if not missing_translation and not (category or tags) else 2
    if expected_worker_count:
        qtbot.waitUntil(lambda: len(request_events) == expected_worker_count, timeout=5000)
        qtbot.waitUntil(lambda: not window._video_title_workers, timeout=5000)
    else:
        qtbot.waitUntil(
            lambda: not page._automatic_submission_timer.isActive(), timeout=1000
        )

    expected_mask = (
        missing_translation,
        category,
        tags,
    )
    assert len(request_events) == expected_worker_count
    snapshots_by_record = {
        str(snapshot["record_id"]): snapshot
        for _key, _title, snapshot in request_events
        if snapshot is not None
    }
    if expected_worker_count:
        assert set(snapshots_by_record) == {record_a.record_id, record_b.record_id}
        assert len(core_calls) == len(api_calls) == 2
        assert not controller_calls
        core_by_title = {str(call["title"]): call for call in core_calls}
        api_by_title = {str(payload["title"]): payload for payload in api_calls}
        for record, title in ((record_a, "Title A"), (record_b, "Title B")):
            snapshot = snapshots_by_record[record.record_id]
            assert (
                bool(snapshot["include_title"]),
                bool(snapshot["include_category"]),
                bool(snapshot["include_tags"]),
            ) == expected_mask
            expected_request_title = (
                title if missing_translation else f"Existing {title[-1]}"
            )
            assert snapshot["title"] == expected_request_title
            call = core_by_title[expected_request_title]
            assert (
                bool(call["include_title"]),
                bool(call["include_category"]),
                bool(call["include_tags"]),
            ) == expected_mask
            payload = api_by_title[expected_request_title]
            assert payload["title"] == expected_request_title
            if not missing_translation:
                assert "translated_title" not in payload
            expected_translation = (
                f"Localized {title}" if missing_translation else f"Existing {title[-1]}"
            )
            assert record.source.translated_title == expected_translation
            assert record.archive_meta.title == expected_translation
            candidates = page._automatic_candidate_snapshot(record)
            if category:
                assert candidates.category_tid == recommendation_tid
            if tags:
                assert candidates.tags == (f"Suggested {expected_request_title}",)
    else:
        assert not core_calls
        assert not controller_calls
        assert not api_calls
        assert record_a.source.translated_title == "Existing A"
        assert record_b.source.translated_title == "Existing B"

    total_workers = len(core_calls)
    total_api_calls = len(api_calls)
    page.request_automatic_submissions(delay_ms=0)
    page.request_automatic_submissions(delay_ms=0)
    page._start_automatic_submissions()
    page.on_api_config_changed(window.api_config)
    page._recommendations.check_automatic(delay_ms=0)
    qtbot.waitUntil(
        lambda: not page._automatic_submission_timer.isActive(), timeout=1000
    )
    qtbot.wait(0)
    assert len(core_calls) == total_workers
    assert len(api_calls) == total_api_calls
    assert not controller_calls
