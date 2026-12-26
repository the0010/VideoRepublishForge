"""Speech source routing and task-owned text remain independent of preferences."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from gui.components.speech_backend_settings import SpeechBackendSettings
from gui.components.speech_text_input import SpeechTextInputDialog, read_text_input
from gui.pages.whisper_transcribe_page import WhisperTranscribePage, _input_key
from subforge_app.speech.settings import normalize_speech_settings
from subforge_app.speech.adapters.qwen import QwenASRAdapter


def _page(qtbot, monkeypatch):
    monkeypatch.setattr(WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda _self: None)
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    return page


def test_old_alignment_mode_and_removed_backend_do_not_control_new_imports():
    settings = normalize_speech_settings({"task_type": "align", "alignment_by_engine": {"qwen3_asr": "wwbe_turbo"}, "wwbe_turbo": {"model_directory_override": "old"}})
    assert settings["task_type"] == "transcribe"
    assert settings["alignment_by_engine"]["qwen3_asr"] == "qwen3_forced_aligner"
    assert "wwbe_turbo" not in settings


def test_qwen_parameters_and_recognition_language_survive_engine_switches(qtbot):
    widget = SpeechBackendSettings()
    qtbot.addWidget(widget)
    widget.apply_settings({"selected_engine": "qwen3_asr"})
    widget.language_combo.setCurrentIndex(widget.language_combo.findData("Arabic"))
    widget.alignment_language_combo.setCurrentIndex(widget.alignment_language_combo.findData("English"))
    widget.max_batch_spin.setValue(4)
    widget.max_tokens_spin.setValue(1024)
    for engine in ("whisper_cpp", "qwen3_asr"):
        widget.engine_combo.setCurrentIndex(widget.engine_combo.findData(engine))
    saved = widget.serialize_settings()
    restored = SpeechBackendSettings()
    qtbot.addWidget(restored)
    restored.apply_settings(saved)
    assert restored.serialize_settings() == saved
    assert saved["qwen3_asr"]["language"] == "Arabic"
    assert saved["qwen3_forced_aligner"]["language"] == "English"
    assert restored.max_batch_spin.value() == 4
    assert restored.max_tokens_spin.value() == 1024
    assert not hasattr(widget, "task_combo")
    assert not hasattr(widget, "wwbe_consent")


def test_text_settings_edit_shared_preferences_and_restore_with_whisper_selected(qtbot):
    widget = SpeechBackendSettings()
    qtbot.addWidget(widget)
    page = widget.build_text_settings()
    qtbot.addWidget(page)
    fields = widget.text_setting_controls
    fields["language"].setCurrentIndex(fields["language"].findData("English"))
    fields["aligner_directory"].setText("D:/Models/aligner")
    fields["model"].setCurrentIndex(1)
    fields["batch_size"].setValue(4)
    assert widget.max_tokens_spin.value() == fields["max_tokens"].value() == 512
    assert fields["max_tokens"].singleStep() == widget.max_tokens_spin.singleStep() == 128
    fields["max_tokens"].stepUp()
    assert widget.max_tokens_spin.value() == 640
    fields["max_tokens"].setValue(0)
    saved = widget.serialize_settings()
    assert saved["selected_engine"] == "whisper_cpp"
    assert saved["alignment_by_engine"]["whisper_cpp"] == "none"
    assert saved["qwen3_forced_aligner"]["language"] == "English"
    assert saved["qwen3_forced_aligner"]["model_directory_override"] == "D:/Models/aligner"
    assert saved["qwen3_asr"]["model_id"] == "qwen3-asr-1.7b"
    widget.apply_settings(saved)
    assert widget.serialize_settings() == saved
    widget.max_batch_spin.setValue(8)
    assert fields["batch_size"].value() == 8
    for engine in ("qwen3_asr", "whisper_cpp"):
        widget.engine_combo.setCurrentIndex(widget.engine_combo.findData(engine))
    assert fields["aligner_directory"].text() == "D:/Models/aligner"


def test_custom_qwen_parameters_reach_model_constructor():
    calls = []
    cuda = SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True)
    torch = SimpleNamespace(cuda=cuda, bfloat16=object())
    qwen = SimpleNamespace(Qwen3ASRModel=SimpleNamespace(from_pretrained=lambda *args, **kwargs: calls.append(kwargs)))
    QwenASRAdapter("model", torch_module=torch, qwen_module=qwen, inference_options={"max_inference_batch_size": 4, "max_new_tokens": 1024})
    assert calls[0]["max_inference_batch_size"] == 4
    assert calls[0]["max_new_tokens"] == 1024
    with pytest.raises(ValueError):
        QwenASRAdapter("model", torch_module=torch, qwen_module=qwen, inference_options={"max_new_tokens": True})
    assert len(calls) == 1


def test_long_text_locator_freezes_selected_model_revision_and_lease(monkeypatch, tmp_path):
    from subforge_app.components import speech_models, package_leases

    root = tmp_path / "installed"
    root.mkdir()
    calls, leases = [], []
    monkeypatch.setattr(speech_models, "resolve_speech_model", lambda model, **kwargs: calls.append((model, kwargs)) or root)
    monkeypatch.setattr(speech_models, "resolved_model_revision", lambda model, path: "frozen-revision")
    lease = object()
    monkeypatch.setattr(package_leases, "acquire_package_lease", lambda path, **kwargs: lease)
    snapshot = WhisperTranscribePage._freeze_alignment_locator({"qwen3_asr": {
        "model_id": "qwen3-asr-1.7b", "model_directory_override": "chosen", "context": "Names",
    }}, leases)
    assert calls == [("qwen3-asr-1.7b", {"user_override": "chosen"})]
    assert snapshot == {"model_id": "qwen3-asr-1.7b", "model_directory": str(root.resolve()),
                        "model_revision": "frozen-revision", "context": "Names"}
    assert leases == [lease]


def test_missing_locator_does_not_download_or_select_another_model(monkeypatch):
    from subforge_app.components import speech_models

    calls = []

    def missing(model, **kwargs):
        calls.append(model)
        raise ValueError("not installed")

    monkeypatch.setattr(speech_models, "resolve_speech_model", missing)
    assert WhisperTranscribePage._freeze_alignment_locator({"qwen3_asr": {"model_id": "qwen3-asr-1.7b"}}, []) == {}
    assert calls == ["qwen3-asr-1.7b"]


def test_text_batch_freezes_each_pair_without_changing_video_preferences(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    page.speech_backend_settings.alignment_language_combo.setCurrentIndex(3)
    monkeypatch.setattr(page, "_persist_settings", lambda: True)
    monkeypatch.setattr(page, "_resolve_speech_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(page, "_try_start_next", lambda: None)
    media = [tmp_path / "a.mp4", tmp_path / "b.mp4"]
    for path, text in zip(media, ("first", "second")):
        path.write_bytes(b"media")
        page.add_text_pair(str(path), {"text": text})
    assert page.input_list.count() == 0
    assert page.text_input_list.count() == 2
    page._start_text_inputs()
    snapshot = page._speech_snapshot
    assert snapshot["settings"]["task_type"] == "align"
    assert snapshot["settings"]["alignment_by_engine"]["whisper_cpp"] == "qwen3_forced_aligner"
    assert snapshot["inputs"]["text_inputs"][_input_key(str(media[0]))]["text"] == "first"
    assert snapshot["inputs"]["text_inputs"][_input_key(str(media[1]))]["text"] == "second"
    page._text_inputs[_input_key(str(media[0]))]["text"] = "changed after start"
    assert snapshot["inputs"]["text_inputs"][_input_key(str(media[0]))]["text"] == "first"
    assert page.serialize_speech_settings()["task_type"] == "transcribe"
    assert "text_inputs" not in page.serialize_speech_settings()


def test_srt_direct_output_preserves_original_and_does_not_overwrite(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    source = tmp_path / "source.srt"
    content = "1\n00:00:01,000 --> 00:00:02,000\n原文\n"
    source.write_text(content, encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    (output / source.name).write_text("keep", encoding="utf-8")
    page.text_output_edit.setText(str(output))
    monkeypatch.setattr("gui.pages.whisper_transcribe_page.FileDialog.getOpenFileName", lambda *_a: (str(source), ""))
    emitted = []
    page.transcribe_finished.connect(emitted.append)
    page._direct_srt_output()
    assert len(emitted) == 1
    assert Path(emitted[0]).read_text(encoding="utf-8") == content
    assert (output / source.name).read_text(encoding="utf-8") == "keep"
    assert source.read_text(encoding="utf-8") == content
    assert not page._jobs


def test_dialog_source_switch_does_not_reuse_unselected_file_or_preview(qtbot, tmp_path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"media")
    text = tmp_path / "source.txt"
    text.write_text("file text", encoding="utf-8")
    dialog = SpeechTextInputDialog(str(media), read_text_input(str(text)), lambda: {"text": "preview"})
    qtbot.addWidget(dialog)
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("paste"))
    dialog.text_edit.setPlainText("typed text")
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("preview"))
    dialog._submit()
    assert dialog.result() == 0
    dialog._take_preview()
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("paste"))
    assert dialog.text_edit.toPlainText() == "typed text"
    dialog._submit()
    assert dialog.text_input["text"] == "typed text"
    assert dialog.text_input["text_path"] == ""


def test_online_subtitle_choice_freezes_fallback_and_uses_the_text_workspace(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    media = tmp_path / "online.mp4"
    media.write_bytes(b"media")
    subtitle = tmp_path / "online.srt"
    subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n", encoding="utf-8")
    assert not page.try_align_online_subtitle(str(media), str(subtitle))
    controls = page.speech_backend_settings
    controls.online_timing_combo.setCurrentIndex(controls.online_timing_combo.findData("qwen"))
    controls.alignment_language_combo.setCurrentIndex(controls.alignment_language_combo.findData("English"))
    monkeypatch.setattr(page, "_persist_settings", lambda: True)
    monkeypatch.setattr(page, "_resolve_speech_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(page, "_try_start_next", lambda: None)
    assert page.try_align_online_subtitle(str(media), str(subtitle))
    assert page._speech_snapshot["inputs"]["online_fallback_srt"] == str(subtitle)
    assert page.sub_navigation.currentRouteKey() == "text-task"
    assert page.input_list.count() == 0


def test_failed_online_alignment_outputs_original_but_cancellation_does_not(tmp_path):
    from tests.test_speech_ui import _ProtocolHost, _result_job

    for stopped in (False, True):
        host = _ProtocolHost()
        job, _ = _result_job(tmp_path / str(stopped), stop_requested=stopped)
        original = tmp_path / f"original-{stopped}.srt"
        original.write_text("online source", encoding="utf-8")
        job["online_fallback_srt"] = str(original)
        job["speech_worker_error"] = "alignment failed"
        host._finish_speech_process(job, 1)
        assert host._successful_outputs == ([] if stopped else [str(original)])
        assert host.events == ([] if stopped else ["source", "finished"])


def test_online_fallback_also_handles_worker_launch_failure(qtbot, tmp_path):
    from PyQt5.QtCore import QObject, QProcess
    from tests.test_speech_ui import _ProtocolHost, _result_job

    host = _ProtocolHost()
    job, _ = _result_job(tmp_path)
    original = tmp_path / "online-original.srt"
    original.write_text("online source", encoding="utf-8")
    job["online_fallback_srt"] = str(original)
    process = QObject()
    host.sender = lambda: process
    host._jobs = {process: job}
    job["speech_protocol"] = True
    host._flush_stderr_residual = lambda _job: None
    WhisperTranscribePage._on_error_occurred(host, QProcess.FailedToStart)
    assert host._finished_count == 1
    assert host._successful_outputs == [str(original)]
    assert not host._jobs


def test_locator_progress_shows_the_current_stage_and_chunk(tmp_path):
    from tests.test_speech_ui import _ProtocolHost, _result_job

    host = _ProtocolHost()
    job, _ = _result_job(tmp_path)
    states = []
    host._set_job_state = lambda *args, **kwargs: states.append(kwargs)
    request = job["speech_request"]
    host._consume_speech_events(job, [{"schema_version": 1, "job_id": request.job_id, "seq": 1,
                                     "type": "progress", "stage": "locating", "current": 3, "total": 25}])
    assert states == [{"detail": "定位原文 3/25 段", "progress": None}]
