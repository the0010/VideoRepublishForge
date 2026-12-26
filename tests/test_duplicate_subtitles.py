from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from core.llm.types import APIConfig
import gui.main_window as main_window_module
from gui.main_window import MainWindow
from gui.pages.whisper_transcribe_page import (
    WhisperTranscribePage,
    _duplicate_output_run_counts,
    _duplicate_output_spans,
    _read_duplicate_check_texts,
)
from subforge_app.duplicate_subtitles import (
    consecutive_duplicate_spans,
    format_ordinal_spans,
)
from subforge_app.progress_manager import ProgressManager, build_progress_contract
from subforge_app.srt_parser import Subtitle
from subforge_app.translator import BATCH_MODE_FIXED, BatchConfig, TranslateConfig, Translator
from tests.support import TEST_QSETTINGS_ORG, test_qsettings as QSettings


def _subtitles(texts: list[str]) -> list[Subtitle]:
    return [
        Subtitle(
            id=index,
            start=f"00:00:{index:02d},000",
            end=f"00:00:{index + 1:02d},000",
            text=text,
        )
        for index, text in enumerate(texts, start=1)
    ]


def _config(
    *,
    threshold: int = 10,
    context_revision: str = "disabled",
    context_size: int = 1,
    max_count: int = 100,
    enabled: bool = True,
) -> TranslateConfig:
    return TranslateConfig(
        batch=BatchConfig(
            mode=BATCH_MODE_FIXED,
            max_count=max_count,
            context_size=context_size,
        ),
        context_revision=context_revision,
        skip_duplicate_subtitles=enabled,
        duplicate_subtitle_threshold=threshold,
    )


def _run_translation(
    monkeypatch,
    subtitles: list[Subtitle],
    config: TranslateConfig,
    *,
    detect_texts: dict[int, str] | None = None,
    progress: ProgressManager | None = None,
    selected_ids: list[int] | None = None,
    response=None,
    log_messages: list[str] | None = None,
    batch_callback=None,
):
    translator = Translator(
        api_config=APIConfig(),
        translate_config=config,
        progress=progress,
        detect_texts=detect_texts,
        log_callback=(log_messages.append if log_messages is not None else lambda _message: None),
        batch_callback=batch_callback,
    )
    requests: list[list[int]] = []

    def call(_system_prompt, _user_prompt, expected_ids, _context_revision):
        ids = list(expected_ids)
        requests.append(ids)
        if response is not None:
            return response(len(requests), ids)
        return {
            "translations": [
                {"id": sub_id, "translated_text": f"translated-{sub_id}"}
                for sub_id in ids
            ]
        }

    monkeypatch.setattr(translator, "_call_with_retry", call)
    translations = translator.translate(subtitles, selected_ids=selected_ids)
    return translations, requests, translator


def test_consecutive_duplicate_spans_use_strict_threshold_and_exact_text():
    assert consecutive_duplicate_spans(["same"] * 10, 10) == []
    assert consecutive_duplicate_spans(["same"] * 11, 10) == [(0, 11)]
    assert consecutive_duplicate_spans(["same"] * 6 + [None] + ["same"] * 6, 10) == []
    assert consecutive_duplicate_spans(["same", "same ", "same"] * 4, 10) == []
    assert consecutive_duplicate_spans(["same"] * 11, "bad") == [(0, 11)]


@pytest.mark.parametrize(
    ("count", "expected_request_ids"),
    [(10, list(range(1, 11))), (11, [1])],
)
def test_translation_skips_only_runs_longer_than_the_threshold(
    monkeypatch, count, expected_request_ids
):
    subtitles = _subtitles(["same"] * count)
    _translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(max_count=100),
    )

    assert [sub_id for request in requests for sub_id in request] == expected_request_ids


def test_translation_duplicate_detection_uses_original_text_not_processed_text(
    monkeypatch,
):
    subtitles = _subtitles(["same processed replacement"] * 11)
    raw_texts = {index: f"different original {index}" for index in range(1, 12)}

    _translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(max_count=100),
        detect_texts=raw_texts,
    )

    assert requests == [list(range(1, 12))]


def test_translation_logs_each_file_range_and_nonsequential_subtitle_ids(monkeypatch):
    ids = [7, *range(101, 112), 50, *range(201, 212)]
    source_texts = ["intro", *("same A" for _ in range(11)), "middle", *("same B" for _ in range(11))]
    subtitles = [
        Subtitle(
            id=sub_id,
            start="00:00:00,000",
            end="00:00:01,000",
            text=f"processed {position}",
        )
        for position, sub_id in enumerate(ids, start=1)
    ]
    detect_texts = dict(zip(ids, source_texts))
    messages: list[str] = []

    _translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(max_count=100),
        detect_texts=detect_texts,
        log_messages=messages,
    )

    assert requests == [[7, 101, 50, 201]]
    assert any(
        "第2–12条（字幕 ID 101–111）、第14–24条（字幕 ID 201–211）" in message
        for message in messages
    )


def test_original_duplicate_run_shares_one_real_translation_across_batches_and_resume(
    monkeypatch,
):
    subtitles = _subtitles(["prepared"] * 11)
    raw_texts = {index: "exact source" for index in range(1, 12)}
    progress = ProgressManager()
    config = _config(max_count=2)

    first_translations, first_requests, _first = _run_translation(
        monkeypatch,
        subtitles,
        config,
        detect_texts=raw_texts,
        progress=progress,
    )
    second_translations, second_requests, _second = _run_translation(
        monkeypatch,
        subtitles,
        config,
        detect_texts=raw_texts,
        progress=progress,
    )

    assert first_requests == [[1]]
    assert second_requests == []
    assert first_translations == {index: "translated-1" for index in range(1, 12)}
    assert second_translations == first_translations


def test_force_all_payload_drops_a_single_duplicate_context_alias(monkeypatch):
    subtitles = _subtitles(["unique", *(["same"] * 11), "tail"])
    _translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(
            context_revision="force_all",
            context_size=1,
            max_count=2,
        ),
    )

    assert requests == [[1, 2], [13]]


def test_failed_representative_uses_an_alias_only_after_real_success(monkeypatch):
    subtitles = _subtitles(["same"] * 11)

    def succeed_from_alias(call_index, ids):
        if call_index == 1:
            return None
        return {
            "translations": [
                {"id": sub_id, "translated_text": "real fallback translation"}
                for sub_id in ids
            ]
        }

    translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(max_count=100),
        response=succeed_from_alias,
    )

    assert requests == [[1], [2]]
    assert translations == {
        sub_id: "real fallback translation" for sub_id in range(1, 12)
    }


def test_failed_representative_and_fallback_do_not_create_translations(monkeypatch):
    subtitles = _subtitles(["same"] * 11)
    translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(max_count=100),
        response=lambda _call_index, _ids: None,
    )

    assert requests == [[1], [2]]
    assert translations == {}


def test_retranslate_selected_shares_the_fresh_representative_result(monkeypatch):
    subtitles = _subtitles(["same"] * 11)
    translator = Translator(
        api_config=APIConfig(),
        translate_config=_config(max_count=2),
        log_callback=lambda _message: None,
    )
    requests: list[list[int]] = []

    def call(_system_prompt, _user_prompt, expected_ids, _context_revision):
        ids = list(expected_ids)
        requests.append(ids)
        return {
            "translations": [
                {"id": sub_id, "translated_text": "fresh translation"}
                for sub_id in ids
            ]
        }

    monkeypatch.setattr(translator, "_call_with_retry", call)
    result = translator.retranslate_selected(
        subtitles, {sub_id: "old" for sub_id in range(1, 12)}, list(range(1, 12))
    )

    assert requests == [[1]]
    assert result == {sub_id: "fresh translation" for sub_id in range(1, 12)}


@pytest.mark.parametrize("context_revision", ["disabled", "force_all"])
def test_retranslating_one_selected_duplicate_still_calls_the_model(
    monkeypatch, context_revision
):
    subtitles = _subtitles(["same"] * 11)
    translator = Translator(
        api_config=APIConfig(),
        translate_config=_config(context_revision=context_revision),
        log_callback=lambda _message: None,
    )
    requests: list[list[int]] = []

    def call(_system_prompt, _user_prompt, expected_ids, _context_revision):
        ids = list(expected_ids)
        requests.append(ids)
        return {
            "translations": [
                {"id": sub_id, "translated_text": "fresh selected translation"}
                for sub_id in ids
            ]
        }

    monkeypatch.setattr(translator, "_call_with_retry", call)
    result = translator.retranslate_selected(subtitles, {3: "old"}, [3])

    assert requests == [[3]]
    assert result == {3: "fresh selected translation"}


def test_cross_batch_fallback_clears_the_earlier_failed_progress(monkeypatch):
    subtitles = _subtitles(["same"] * 11)
    progress = ProgressManager()

    def succeed_in_second_batch(call_index, ids):
        if call_index == 1:
            return None
        return {
            "translations": [
                {"id": sub_id, "translated_text": "real cross-batch fallback"}
                for sub_id in ids
            ]
        }

    translations, requests, translator = _run_translation(
        monkeypatch,
        subtitles,
        _config(max_count=1),
        progress=progress,
        response=succeed_in_second_batch,
    )

    assert requests == [[1], [2]]
    assert translations == {
        sub_id: "real cross-batch fallback" for sub_id in range(1, 12)
    }
    assert translator.progress_snapshot().failed_count == 0
    assert translator.progress_snapshot().succeeded_count == 11


def test_long_translation_is_reused_for_duplicates_without_truncation(monkeypatch):
    subtitles = _subtitles(["same"] * 11)
    progress = ProgressManager()
    config = _config(max_count=2)
    full_translation = "x" * 300 + "尾部必须保留"
    emitted = []

    translations, requests, _translator = _run_translation(
        monkeypatch,
        subtitles,
        config,
        progress=progress,
        batch_callback=emitted.append,
        response=lambda _index, ids: {
            "translations": [
                {"id": sub_id, "translated_text": full_translation}
                for sub_id in ids
            ]
        },
    )

    assert requests == [[1]]
    assert translations == {sub_id: full_translation for sub_id in range(1, 12)}
    assert progress.get_all_translations() == translations
    assert emitted and all(set(payload) == {"translations"} for payload in emitted)
    assert all(
        text == full_translation
        for payload in emitted
        for text in payload["translations"].values()
    )
    assert all("overlong_translation_ids" not in record for record in progress._batches.values())


def _write_srt(
    path: Path, texts: list[str | None], ids: list[int] | None = None
) -> None:
    blocks = []
    cue_ids = ids or list(range(1, len(texts) + 1))
    for index, (sub_id, text) in enumerate(zip(cue_ids, texts), start=1):
        if text is None:
            blocks.append(f"bad block {index}")
        else:
            blocks.append(
                f"{sub_id}\n00:00:{index:02d},000 --> 00:00:{index + 1:02d},000\n{text}"
            )
    path.write_text("\n\n".join(blocks), encoding="utf-8")


@pytest.fixture
def duplicate_main_window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "subforge_app.user_settings._LEGACY_SETTINGS_PATH",
        tmp_path / "ui_settings.json",
    )
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "DuplicateMainWindow")
    QSettings(TEST_QSETTINGS_ORG, "DuplicateMainWindow").clear()
    QSettings(TEST_QSETTINGS_ORG, "UserSettingsTest").clear()
    from subforge_app.user_settings import clear_user_settings_cache

    clear_user_settings_cache()
    window = MainWindow()
    qtbot.addWidget(window)
    yield window
    window.close()


@pytest.mark.parametrize(
    ("output_format", "content"),
    [
        (
            "vtt",
            "WEBVTT\n\n" + "\n\n".join(
                f"00:{index:02d}.000 --> 00:{index + 1:02d}.000\nsame"
                for index in range(11)
            ),
        ),
        (
            "txt",
            "\n".join(
                f"[{index:02d}:00:00.000 --> {index + 1:02d}:00:00.000] same"
                for index in range(11)
            ),
        ),
        (
            "lrc",
            "\n".join(f"[{index:02d}:00.00]same" for index in range(11)),
        ),
        (
            "csv",
            "start,end,text\n" + "\n".join(f"{index},{index + 1},same" for index in range(11)),
        ),
        (
            "json",
            json.dumps({"transcription": [{"text": "same"} for _ in range(11)]}),
        ),
        (
            "json-full",
            json.dumps({"transcription": [{"text": "same", "tokens": []} for _ in range(11)]}),
        ),
    ],
)
def test_warning_parser_checks_all_whisper_output_formats(
    tmp_path, output_format, content
):
    path = tmp_path / f"out.{ 'json' if output_format == 'json-full' else output_format }"
    path.write_text(content, encoding="utf-8")

    assert _duplicate_output_run_counts(str(path), output_format, 10) == [11]


def test_srt_warning_uses_consecutive_runs_and_bad_blocks_break_them(tmp_path):
    path = tmp_path / "output.srt"
    _write_srt(path, ["same"] * 10 + ["other"] + ["same"] * 10)
    assert _duplicate_output_run_counts(str(path), "srt", 10) == []

    _write_srt(path, ["same"] * 10 + [None] + ["same"] * 10)
    assert _duplicate_output_run_counts(str(path), "srt", 10) == []


def test_duplicate_warning_holds_only_the_affected_output(qtbot, tmp_path, caplog):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    duplicate_path = tmp_path / "duplicate.srt"
    healthy_path = tmp_path / "healthy.srt"
    _write_srt(duplicate_path, ["same"] * 11)
    _write_srt(healthy_path, ["text 1", "text 2", "text 3", "text 4", "text 5", "text 6"])
    job = {
        "output_format": "srt",
        "settings": {
            "duplicate_warning_enabled": True,
            "duplicate_warning_threshold": 10,
        },
    }

    with caplog.at_level(logging.WARNING, logger="gui.pages.whisper_transcribe_page"):
        warning = page._inspect_duplicate_output(str(duplicate_path), job)
    healthy_warning = page._inspect_duplicate_output(str(healthy_path), job)

    assert warning == {
        "threshold": 10,
        "count": 11,
        "run_count": 1,
        "ranges": "第1–11条",
        "format": "srt",
    }
    assert healthy_warning is None
    assert page.duplicate_warning_for_output(str(duplicate_path)) == warning
    assert page.duplicate_warning_for_output(str(healthy_path)) is None
    assert "第1–11条" in page.log_area.toPlainText()
    assert "第1–11条" in caplog.text


def test_srt_warning_logs_all_ranges_by_file_order_with_nonsequential_ids(
    qtbot, tmp_path, caplog
):
    path = tmp_path / "multiple-runs.srt"
    texts = ["same A"] * 11 + [None] + ["same B"] * 11
    _write_srt(path, texts, ids=[100 + 2 * index for index in range(len(texts))])
    expected = "第1–11条、第13–23条"
    spans = _duplicate_output_spans(str(path), "srt", 10)

    assert spans == [(0, 11), (12, 23)]
    assert format_ordinal_spans(spans) == expected

    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    job = {
        "output_format": "srt",
        "settings": {
            "duplicate_warning_enabled": True,
            "duplicate_warning_threshold": 10,
        },
    }
    with caplog.at_level(logging.WARNING, logger="gui.pages.whisper_transcribe_page"):
        warning = page._inspect_duplicate_output(str(path), job)

    assert warning["ranges"] == expected
    assert expected in page.log_area.toPlainText()
    assert expected in caplog.text


def test_immediate_duplicate_warning_blocks_auto_import_even_when_translation_is_off(
    duplicate_main_window, monkeypatch, tmp_path
):
    window = duplicate_main_window
    page = window.whisper_transcribe_page
    page.auto_translate_results_check.setChecked(False)
    path = tmp_path / "duplicate-immediate.srt"
    _write_srt(path, ["same"] * 11)
    warning = page._inspect_duplicate_output(
        str(path),
        {
            "output_format": "srt",
            "settings": {
                "duplicate_warning_enabled": True,
                "duplicate_warning_threshold": 10,
            },
        },
    )
    imported = []
    translated = []
    notices = []
    original_import = window.translation_controller._import_subtitle_paths
    def record_import(paths, **kwargs):
        imported.append(list(paths))
        return original_import(paths, **kwargs)
    monkeypatch.setattr(window.translation_controller, "_import_subtitle_paths", record_import)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: translated.append(kwargs),
    )
    monkeypatch.setattr(
        main_window_module.InfoBar,
        "warning",
        lambda **kwargs: notices.append(kwargs),
    )

    window.translation_controller._on_whisper_transcribe_file_finished(str(path))

    assert warning is not None
    assert imported == []
    assert translated == []
    assert notices and notices[0]["title"] == "重复字幕警告"
    assert "重复字幕警告" in window.workspace_page.log_text.toPlainText()
    assert "第1–11条" in window.workspace_page.log_text.toPlainText()


def test_batch_recovery_skips_warned_file_and_imports_healthy_output(
    duplicate_main_window, monkeypatch, tmp_path
):
    window = duplicate_main_window
    page = window.whisper_transcribe_page
    page.auto_translate_results_check.setChecked(True)
    duplicate_path = tmp_path / "duplicate-recovered.srt"
    healthy_path = tmp_path / "healthy-recovered.srt"
    _write_srt(duplicate_path, ["same"] * 11)
    _write_srt(
        healthy_path,
        ["line 1", "line 2", "line 3", "line 4", "line 5", "line 6"],
    )
    job = {
        "output_format": "srt",
        "settings": {
            "duplicate_warning_enabled": True,
            "duplicate_warning_threshold": 10,
        },
    }
    assert page._inspect_duplicate_output(str(duplicate_path), job) is not None
    assert page._inspect_duplicate_output(str(healthy_path), job) is None
    imported = []
    translated = []
    notices = []
    original_import = window.translation_controller._import_subtitle_paths
    def record_import(paths, **kwargs):
        imported.append(list(paths))
        return original_import(paths, **kwargs)
    monkeypatch.setattr(window.translation_controller, "_import_subtitle_paths", record_import)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all",
        lambda *args, **kwargs: translated.append(kwargs),
    )
    monkeypatch.setattr(
        main_window_module.InfoBar,
        "warning",
        lambda **kwargs: notices.append(kwargs),
    )

    # Simulate a missed per-file signal; the batch recovery path checks the
    # warning cache before it adds any result to the translation queue.
    window.translation_controller._on_whisper_transcribe_batch_finished(
        [str(duplicate_path), str(healthy_path)]
    )

    assert imported == [[str(healthy_path)]]
    assert len(translated) == 1
    assert translated[0]["accept_dynamic_inputs"] is True
    assert translated[0]["_request"].document_ids == (window.translation_controller._translation_session_manager.document_id_for_path(str(healthy_path)),)
    assert len(notices) == 1
    assert window.translation_controller._whisper_srt_path_key(str(duplicate_path)) in window.translation_controller._whisper_handled_srt_paths
    assert "第1–11条" in window.workspace_page.log_text.toPlainText()


def test_duplicate_settings_are_persisted_in_their_modules(tmp_path):
    from subforge_app.user_settings import UserSettingsStore

    settings_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=settings_path)
    settings = store.load()
    settings.update({
        "skip_duplicate_subtitles": False,
        "duplicate_subtitle_threshold": 7,
    })
    settings["whisper_transcribe"].update({
        "duplicate_warning_enabled": False,
        "duplicate_warning_threshold": 9,
    })
    store.save(settings)

    restored = UserSettingsStore(legacy_path=settings_path).load()
    assert restored["skip_duplicate_subtitles"] is False
    assert restored["duplicate_subtitle_threshold"] == 7
    assert restored["whisper_transcribe"]["duplicate_warning_enabled"] is False
    assert restored["whisper_transcribe"]["duplicate_warning_threshold"] == 9


def test_legacy_duplicate_thresholds_migrate_once_and_keep_manual_five(tmp_path):
    from subforge_app.user_settings import (
        UserSettingsStore,
        _migrate_raw_settings,
        clear_user_settings_cache,
        default_user_settings,
    )

    assert default_user_settings()["duplicate_subtitle_threshold"] == 10
    assert default_user_settings()["whisper_transcribe"][
        "duplicate_warning_threshold"
    ] == 10
    nondefault = _migrate_raw_settings({
        "duplicate_subtitle_threshold": 7,
        "whisper_transcribe": {"duplicate_warning_threshold": 9},
    })
    assert nondefault["duplicate_subtitle_threshold"] == 7
    assert nondefault["whisper_transcribe"]["duplicate_warning_threshold"] == 9

    snapshot = tmp_path / "ui_settings.json"
    native = QSettings(TEST_QSETTINGS_ORG, "UserSettingsTest")
    native.clear()
    native.setValue("migration/legacy_import_version", 1)
    native.setValue("migration/online_video_import_version", 1)
    native.setValue("settings/duplicate_subtitle_threshold", 5)
    native.setValue("settings/whisper_transcribe/duplicate_warning_threshold", 5)
    native.sync()
    clear_user_settings_cache()

    store = UserSettingsStore(legacy_path=snapshot)
    migrated = store.load()
    assert migrated["duplicate_subtitle_threshold"] == 10
    assert migrated["whisper_transcribe"]["duplicate_warning_threshold"] == 10
    assert migrated["duplicate_threshold_defaults_version"] == 2
    assert native.value("settings/duplicate_subtitle_threshold") == 10
    assert native.value("settings/whisper_transcribe/duplicate_warning_threshold") == 10
    assert json.loads(snapshot.read_text(encoding="utf-8")) == migrated

    migrated["duplicate_subtitle_threshold"] = 5
    migrated["whisper_transcribe"]["duplicate_warning_threshold"] = 5
    store.save(migrated)
    preserved = UserSettingsStore(legacy_path=snapshot).load()
    assert preserved["duplicate_subtitle_threshold"] == 5
    assert preserved["whisper_transcribe"]["duplicate_warning_threshold"] == 5
    assert preserved["duplicate_threshold_defaults_version"] == 2
    assert native.value("settings/duplicate_subtitle_threshold") == 5
    assert native.value("settings/whisper_transcribe/duplicate_warning_threshold") == 5
    assert json.loads(snapshot.read_text(encoding="utf-8")) == preserved

    store.update_section("whisper_transcribe", preserved["whisper_transcribe"])
    updated = UserSettingsStore(legacy_path=snapshot).load()
    assert updated["duplicate_subtitle_threshold"] == 5
    assert updated["whisper_transcribe"]["duplicate_warning_threshold"] == 5
    assert updated["duplicate_threshold_defaults_version"] == 2
    assert json.loads(snapshot.read_text(encoding="utf-8")) == updated
    assert native.value("settings/duplicate_subtitle_threshold") == 5
    assert native.value("settings/whisper_transcribe/duplicate_warning_threshold") == 5


def test_translation_workspace_displays_reused_duplicate_count(duplicate_main_window):
    window = duplicate_main_window

    window.translation_controller._update_duplicate_skip_hint(4)

    assert not window.workspace_page.duplicate_skip_hint_label.isHidden()
    assert "已复用 4 条译文" in window.workspace_page.duplicate_skip_hint_label.text()
    assert "阈值 >10 条" in window.workspace_page.duplicate_skip_hint_label.text()

    window.translation_controller._update_duplicate_skip_hint(0)
    assert window.workspace_page.duplicate_skip_hint_label.isHidden()


def test_ui_bad_threshold_values_fall_back_to_ten(qtbot, duplicate_main_window):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.apply_settings({"duplicate_warning_threshold": "invalid"})

    assert duplicate_main_window.duplicate_subtitle_threshold_spin.value() == 10
    assert page.duplicate_warning_threshold_spin.value() == 10
    assert TranslateConfig(duplicate_subtitle_threshold="invalid").duplicate_subtitle_threshold == 10


def test_whisper_job_bad_threshold_falls_back_to_ten(qtbot, tmp_path):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    path = tmp_path / "eleven-identical.srt"
    _write_srt(path, ["same"] * 11)

    warning = page._inspect_duplicate_output(
        str(path),
        {
            "output_format": "srt",
            "settings": {
                "duplicate_warning_enabled": True,
                "duplicate_warning_threshold": "invalid",
            },
        },
    )

    assert warning is not None
    assert warning["threshold"] == 10


def test_progress_contract_tracks_duplicate_skip_settings():
    subtitles = _subtitles(["same"] * 11)
    base = build_progress_contract(subtitles, _config())
    other_threshold = build_progress_contract(
        subtitles, _config(threshold=11)
    )
    disabled = build_progress_contract(subtitles, _config(enabled=False))

    assert base != other_threshold
    assert base != disabled
